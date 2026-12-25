"""Modul 3: Promo Reaktif Pemecah Kebuntuan dengan Proteksi Margin Aman."""

from __future__ import annotations

from math import isfinite
from secrets import choice
from string import ascii_uppercase, digits
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import ProductHPP, PromoRun, WebhookEvent, utcnow
from app.modules.catalog_sync import extract_item_price, fetch_items_base_info, fetch_normal_item_ids
from app.modules.profit_radar import get_hours_since_last_order, has_verified_hpp

ESTIMATED_SHOPEE_FEE_PCT = 8.5  # Estimasi konservatif biaya admin + layanan Shopee


@dataclass
class PromoEvaluation:
    should_trigger: bool
    safe_margin_ok: bool
    hours_since_last_order: Optional[float]
    baseline_margin_pct: float
    estimated_margin_after_pct: float
    recommended_discount_pct: float
    reason: str
    promo_run: Optional[PromoRun] = None


@dataclass
class PromoActionResult:
    ok: bool
    already_processed: bool
    status: str
    message: str
    promo_run: Optional[PromoRun] = None


def _build_voucher_payload(
    *,
    voucher_code: str,
    starts_at: datetime,
    ends_at: datetime,
    min_basket_idr: int,
    discount_pct: float,
) -> dict[str, object]:
    return {
        "voucher_name": f"Flash Reaktif {voucher_code}",
        "voucher_code": voucher_code,
        "start_time": int(starts_at.timestamp()),
        "end_time": int(ends_at.timestamp()),
        "voucher_type": 1,  # 1 = Shop Voucher
        "reward_type": 2,   # 2 = Percentage discount
        "usage_quantity": 10,
        "min_basket_price": min_basket_idr,
        "percentage": int(round(discount_pct)),
        "max_price": int(min_basket_idr * 0.25),
        "display_channel_list": [1],
    }


def evaluate_margin_safety(
    *,
    products: list[ProductHPP],
    proposed_discount_pct: float,
    min_safe_margin_pct: float,
    estimated_platform_fee_pct: float = ESTIMATED_SHOPEE_FEE_PCT,
) -> tuple[bool, float, float]:
    """Bandingkan margin terendah SKU dengan batas toko."""
    if not products or any(
        not isfinite(p.selling_price_idr) or p.selling_price_idr <= 0
        or not has_verified_hpp(p.hpp_idr, p.zero_hpp_confirmed)
        for p in products
    ):
        return False, 0.0, 0.0
    baseline = min(
        (1 - p.hpp_idr / p.selling_price_idr) * 100 - estimated_platform_fee_pct
        for p in products
    )
    after = baseline - round(proposed_discount_pct)
    return after >= min_safe_margin_pct, round(baseline, 2), round(after, 2)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


async def _live_skus(session, client, token, shop_id) -> list[ProductHPP]:
    ids = await fetch_normal_item_ids(
        client, access_token=token, shop_id=shop_id, require_complete=True
    )
    items = await fetch_items_base_info(client, access_token=token, shop_id=shop_id, item_ids=ids)
    if {item.get("item_id") for item in items} != set(ids):
        raise ValueError("Detail katalog Shopee belum lengkap.")
    rows = (await session.scalars(select(ProductHPP).where(ProductHPP.item_id.in_(ids)))).all()
    costs = {(row.item_id, row.model_id): row for row in rows}
    skus = []
    for item in items:
        item_id = item["item_id"]
        if item.get("has_model") is True:
            response = await client.get_model_list(token, shop_id, item_id)
            models = response.get("response", {}).get("model") or []
            if not models or any(not model.get("model_id") for model in models):
                raise ValueError("Daftar varian Shopee belum lengkap.")
        elif item.get("has_model") is False:
            models = [item]
        else:
            raise ValueError("Status varian Shopee belum diketahui.")
        for model in models:
            model_id = model.get("model_id", 0)
            cost = costs.get((item_id, model_id))
            skus.append(ProductHPP(
                item_id=item_id, model_id=model_id,
                hpp_idr=cost.hpp_idr if cost else 0,
                zero_hpp_confirmed=cost.zero_hpp_confirmed if cost else False,
                selling_price_idr=extract_item_price(model),
            ))
    return skus


async def _expire_slots(session: AsyncSession, settings: Settings, shop_id: int) -> None:
    now = utcnow()
    await session.execute(update(PromoRun).where(
        PromoRun.shop_id == shop_id, PromoRun.status == "recommended",
        PromoRun.created_at <= now - timedelta(minutes=settings.reactive_promo_approval_minutes),
    ).values(status="expired", open_shop_id=None))
    await session.execute(update(PromoRun).where(
        PromoRun.shop_id == shop_id, PromoRun.status == "active",
        PromoRun.voucher_id.is_not(None), PromoRun.ends_at <= now,
    ).values(status="ended", open_shop_id=None))
    await session.commit()


async def _has_order_backlog(session: AsyncSession, shop_id: int) -> bool:
    return await session.scalar(select(WebhookEvent.id).where(
        WebhookEvent.code == 3, WebhookEvent.processed.is_(False),
        or_(WebhookEvent.shop_id == shop_id, WebhookEvent.shop_id.is_(None)),
    ).limit(1)) is not None


async def evaluate_and_maybe_launch_reactive_promo(
    session: AsyncSession,
    settings: Settings,
    client: Optional[ShopeeClient] = None,
    token_manager: Optional[TokenManager] = None,
    *,
    shop_id: Optional[int] = None,
    force_activate: bool = False,
) -> PromoEvaluation:
    target_shop_id = shop_id or settings.shopee_shop_id
    hours_idle = await get_hours_since_last_order(session, shop_id=target_shop_id)
    is_cold = hours_idle is None or hours_idle >= settings.cold_shop_hours
    proposed = round(settings.reactive_promo_default_discount_pct)
    if not is_cold and not force_activate:
        return PromoEvaluation(False, False, hours_idle, 0, 0, proposed, "Toko masih aktif.")
    if await _has_order_backlog(session, target_shop_id):
        return PromoEvaluation(False, False, hours_idle, 0, 0, proposed, "Sinkronisasi order masih tertunda.")

    await _expire_slots(session, settings, target_shop_id)
    existing = await session.scalar(select(PromoRun).where(
        PromoRun.shop_id == target_shop_id,
        PromoRun.status.in_(["recommended", "active", "activating", "stopping", "reconcile"]),
    ).limit(1))
    if existing is not None:
        return PromoEvaluation(False, False, hours_idle, 0, 0, proposed,
                               f"Sudah ada promo berstatus {existing.status}.", existing)

    if client is not None and token_manager is not None:
        token = await token_manager.get_valid_access_token(session, target_shop_id)
        try:
            products = await _live_skus(session, client, token, target_shop_id)
        except (ShopeeAPIError, ValueError, TypeError, KeyError):
            return PromoEvaluation(True, False, hours_idle, 0, 0, proposed,
                                   "Cakupan SKU dan harga Shopee belum dapat diverifikasi.")
    else:
        products = list((await session.scalars(select(ProductHPP))).all())
    safe, baseline, after = evaluate_margin_safety(
        products=products, proposed_discount_pct=proposed, min_safe_margin_pct=settings.min_safe_margin_pct,
    )
    if not safe:
        return PromoEvaluation(True, False, hours_idle, baseline, after, proposed,
                               "Margin Guard menahan voucher. Periksa HPP, harga dan margin setiap SKU.")

    now = utcnow()
    run = PromoRun(
        shop_id=target_shop_id, open_shop_id=target_shop_id,
        voucher_code="A" + "".join(choice(ascii_uppercase + digits) for _ in range(4)),
        status="recommended", discount_pct=proposed,
        min_basket_idr=settings.reactive_promo_min_basket_idr,
        estimated_margin_after_pct=after, reason="Evaluasi toko sepi.",
        starts_at=now + timedelta(minutes=2),
        ends_at=now + timedelta(minutes=2, hours=settings.reactive_promo_duration_hours),
    )
    session.add(run)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return PromoEvaluation(False, safe, hours_idle, baseline, after, proposed,
                               "Evaluasi lain sudah mencatat promo untuk toko ini.")
    headline = f"Rekomendasi diskon {proposed}%. Estimasi margin SKU terendah {after}%."
    if not settings.reactive_promo_allow_shop_voucher:
        headline += " Aktivasi voucher seluruh toko belum diizinkan."
    elif (force_activate or settings.reactive_promo_auto_activate) and client and token_manager:
        result = await activate_recommended_promo(
            session, settings, client, token_manager, promo_run_id=run.id, force=force_activate,
        )
        headline = result.message
    return PromoEvaluation(True, safe, hours_idle, baseline, after, proposed, headline, run)


async def activate_recommended_promo(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    promo_run_id: int,
    force: bool = False,
) -> PromoActionResult:
    await _expire_slots(session, settings, settings.shopee_shop_id)
    run = await session.scalar(select(PromoRun).where(
        PromoRun.id == promo_run_id, PromoRun.shop_id == settings.shopee_shop_id,
    ))
    if run is None:
        return PromoActionResult(False, False, "not_found", "Rekomendasi promo tidak ditemukan.")
    if run.status != "recommended":
        return PromoActionResult(False, True, run.status, f"Status promo: {run.status}.", run)
    if not settings.reactive_promo_allow_shop_voucher:
        return PromoActionResult(False, False, run.status, "Aktivasi voucher seluruh toko belum diizinkan.", run)

    token = await token_manager.get_valid_access_token(session, run.shop_id)
    try:
        products = await _live_skus(session, client, token, run.shop_id)
    except (ShopeeAPIError, ValueError, TypeError, KeyError):
        return PromoActionResult(False, False, run.status, "Cakupan SKU dan harga belum terverifikasi.", run)
    safe, _, after = evaluate_margin_safety(
        products=products, proposed_discount_pct=run.discount_pct,
        min_safe_margin_pct=settings.min_safe_margin_pct,
    )
    idle = await get_hours_since_last_order(session, shop_id=run.shop_id)
    active = await session.scalar(select(PromoRun.id).where(
        PromoRun.shop_id == run.shop_id, PromoRun.id != run.id,
        PromoRun.status.in_(["activating", "active", "stopping", "reconcile"]),
    ).limit(1))
    valid = (safe and active is None and not await _has_order_backlog(session, run.shop_id)
             and (force or idle is None or idle >= settings.cold_shop_hours))
    if not valid:
        return PromoActionResult(False, False, run.status,
                                 "Kondisi toko atau margin berubah. Voucher ditahan.", run)

    now = utcnow()
    starts_at = now + timedelta(minutes=2)
    ends_at = starts_at + timedelta(hours=settings.reactive_promo_duration_hours)
    shop_id, code = run.shop_id, run.voucher_code
    try:
        claimed = await session.scalar(update(PromoRun).where(
            PromoRun.id == promo_run_id, PromoRun.status == "recommended",
            PromoRun.created_at > now - timedelta(minutes=settings.reactive_promo_approval_minutes),
        ).values(
            open_shop_id=shop_id, status="activating", starts_at=starts_at, ends_at=ends_at,
            estimated_margin_after_pct=after,
        ).returning(PromoRun.id))
        await session.commit()
    except IntegrityError:
        await session.rollback()
        claimed = None
    if claimed is None:
        return PromoActionResult(False, True, "unavailable", "Promo sudah diklaim atau kedaluwarsa.")

    payload = _build_voucher_payload(
        voucher_code=code, starts_at=starts_at, ends_at=ends_at,
        min_basket_idr=run.min_basket_idr, discount_pct=run.discount_pct,
    )
    try:
        response = await client.add_voucher(access_token=token, shop_id=shop_id, payload=payload)
        voucher_id = int(response.get("response", {}).get("voucher_id") or 0)
    except (ShopeeAPIError, ValueError, TypeError):
        voucher_id = 0
    run.status = "active" if voucher_id > 0 else "reconcile"
    run.voucher_id = voucher_id or None
    await session.commit()
    if run.status == "reconcile":
        message = f"Status voucher {code} belum pasti. Cocokkan di Seller Centre sebelum mengulang."
        return PromoActionResult(False, False, run.status, message, run)
    return PromoActionResult(True, False, run.status, f"Voucher {code} aktif (ID {voucher_id}).", run)


async def stop_active_promos(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    shop_id: Optional[int] = None,
) -> list[str]:
    target = shop_id or settings.shopee_shop_id
    await _expire_slots(session, settings, target)
    runs = (await session.scalars(select(PromoRun).where(
        PromoRun.shop_id == target,
        PromoRun.status.in_(["active", "activating", "stopping", "reconcile"]),
    ))).all()
    if not runs:
        return []
    ended, unresolved = [], []
    token = None
    for run in runs:
        if not run.voucher_id or run.status in {"activating", "stopping"}:
            unresolved.append(run.voucher_code)
            continue
        if token is None:
            token = await token_manager.get_valid_access_token(session, target)
        claim = await session.scalar(update(PromoRun).where(
            PromoRun.id == run.id, PromoRun.status.in_(["active", "reconcile"]),
        ).values(status="stopping").returning(PromoRun.id))
        await session.commit()
        if claim is None:
            unresolved.append(run.voucher_code)
            continue

        try:
            kwargs = dict(access_token=token, shop_id=target, voucher_id=run.voucher_id)
            if _utc(run.starts_at) > utcnow():
                response = await client.delete_voucher(**kwargs)
            else:
                response = await client.end_voucher(**kwargs)
            if str(response.get("response", {}).get("voucher_id")) != str(run.voucher_id):
                raise ValueError("Shopee belum mengonfirmasi ID voucher.")
        except (ShopeeAPIError, ValueError, TypeError):
            run.status = "reconcile"
            unresolved.append(run.voucher_code)
        else:
            run.status = "ended_manual"
            run.open_shop_id = None
            ended.append(run.voucher_code)
        await session.commit()
    if unresolved:
        raise ShopeeAPIError(
            "voucher_reconciliation_required",
            "Periksa voucher " + ", ".join(unresolved) + " di Seller Centre. Status penghentian belum pasti.",
        )
    return ended


async def dismiss_recommended_promo(session: AsyncSession, *, promo_run_id: int) -> PromoActionResult:
    claimed = await session.scalar(update(PromoRun).where(
        PromoRun.id == promo_run_id, PromoRun.status == "recommended",
    ).values(status="dismissed", open_shop_id=None).returning(PromoRun.id))
    await session.commit()
    run = await session.get(PromoRun, promo_run_id, populate_existing=True)
    if run is None:
        return PromoActionResult(False, False, "not_found", "Rekomendasi promo tidak ditemukan.")
    if claimed is None:
        return PromoActionResult(False, True, run.status, f"Status promo: {run.status}.", run)
    return PromoActionResult(True, False, run.status, f"Rekomendasi {run.voucher_code} diabaikan.", run)


async def reconcile_voucher(
    session: AsyncSession, *, promo_run_id: int, shop_id: int,
    voucher_code: str, voucher_id: int | None,
) -> str | None:
    """Catat hasil pengecekan voucher oleh admin di Seller Centre."""
    now = utcnow()
    status = "active" if voucher_id else "ended_manual"
    changed = await session.scalar(update(PromoRun).where(
        PromoRun.id == promo_run_id, PromoRun.shop_id == shop_id, PromoRun.voucher_code == voucher_code,
        or_(
            PromoRun.status == "reconcile",
            (PromoRun.status == "active") & PromoRun.voucher_id.is_(None),
            PromoRun.status.in_(["activating", "stopping"]) & (PromoRun.updated_at < now - timedelta(minutes=5)),
        ),
    ).values(
        status=status, voucher_id=voucher_id, open_shop_id=shop_id if voucher_id else None,
    ).returning(PromoRun.id))
    await session.commit()
    return status if changed is not None else None
