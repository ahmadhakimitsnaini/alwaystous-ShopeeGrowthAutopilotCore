"""Modul 3: Promo Reaktif Pemecah Kebuntuan dengan Proteksi Margin Aman."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import ProductHPP, PromoRun
from app.modules.profit_radar import get_hours_since_last_order

logger = logging.getLogger(__name__)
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
    """Pastikan diskon tidak membuat estimasi margin turun di bawah batas aman.

    Returns:
        (is_safe, baseline_margin_pct, estimated_margin_after_pct)
    """
    valid_products = [p for p in products if p.selling_price_idr > 0 and p.hpp_idr >= 0]
    if not valid_products:
        return False, 0.0, 0.0

    margins = [
        ((p.selling_price_idr - p.hpp_idr) / p.selling_price_idr) * 100.0
        - estimated_platform_fee_pct
        for p in valid_products
    ]
    baseline_margin = round(sum(margins) / len(margins), 2)
    margin_after_discount = round(baseline_margin - proposed_discount_pct, 2)
    is_safe = margin_after_discount >= min_safe_margin_pct
    return is_safe, baseline_margin, margin_after_discount


async def evaluate_and_maybe_launch_reactive_promo(
    session: AsyncSession,
    settings: Settings,
    client: Optional[ShopeeClient] = None,
    token_manager: Optional[TokenManager] = None,
    *,
    shop_id: Optional[int] = None,
    force_activate: bool = False,
) -> PromoEvaluation:
    """Periksa apakah toko sedang 'dingin' dan evaluasi pembuatan micro-voucher."""
    target_shop_id = shop_id or settings.shopee_shop_id
    hours_idle = await get_hours_since_last_order(session, shop_id=target_shop_id)

    # Cegah duplikasi promo yang masih aktif
    now = datetime.now(timezone.utc)
    active_stmt = select(PromoRun).where(
        PromoRun.shop_id == target_shop_id,
        PromoRun.status == "active",
        PromoRun.ends_at > now,
    )
    active_promo = (await session.execute(active_stmt)).scalar_one_or_none()
    if active_promo is not None:
        return PromoEvaluation(
            should_trigger=False,
            safe_margin_ok=True,
            hours_since_last_order=hours_idle,
            baseline_margin_pct=0.0,
            estimated_margin_after_pct=active_promo.estimated_margin_after_pct,
            recommended_discount_pct=active_promo.discount_pct,
            reason=f"Sudah ada promo reaktif aktif ({active_promo.voucher_code}) sampai {active_promo.ends_at.isoformat()}.",
            promo_run=active_promo,
        )

    # Toko dianggap dingin jika belum ada order sama sekali atau idle >= COLD_SHOP_HOURS
    is_cold = hours_idle is None or hours_idle >= settings.cold_shop_hours
    products = (await session.execute(select(ProductHPP))).scalars().all()
    discount_pct = settings.reactive_promo_default_discount_pct

    is_safe, baseline_margin, margin_after = evaluate_margin_safety(
        products=list(products),
        proposed_discount_pct=discount_pct,
        min_safe_margin_pct=settings.min_safe_margin_pct,
    )

    if not is_cold and not force_activate:
        return PromoEvaluation(
            should_trigger=False,
            safe_margin_ok=is_safe,
            hours_since_last_order=hours_idle,
            baseline_margin_pct=baseline_margin,
            estimated_margin_after_pct=margin_after,
            recommended_discount_pct=discount_pct,
            reason=f"Toko masih hangat (order terakhir {hours_idle} jam lalu < ambang {settings.cold_shop_hours} jam).",
        )

    if not is_safe:
        return PromoEvaluation(
            should_trigger=True,
            safe_margin_ok=False,
            hours_since_last_order=hours_idle,
            baseline_margin_pct=baseline_margin,
            estimated_margin_after_pct=margin_after,
            recommended_discount_pct=discount_pct,
            reason=(
                f"DIBATALKAN oleh Margin Guard: diskon {discount_pct}% akan menurunkan estimasi margin "
                f"ke {margin_after}% (di bawah batas aman {settings.min_safe_margin_pct}%). "
                "Lengkapi data HPP & harga jual terlebih dahulu."
            ),
        )

    starts_at = now + timedelta(minutes=2)
    ends_at = starts_at + timedelta(hours=settings.reactive_promo_duration_hours)
    # Kontrak Shopee v2.voucher.add_voucher: voucher_code alfanumerik maks. 5 karakter
    voucher_code = f"A{now.strftime('%H%M')}"[:5]

    should_activate_now = force_activate or settings.reactive_promo_auto_activate
    voucher_id: Optional[int] = None
    status = "recommended"

    if should_activate_now and client is not None and token_manager is not None:
        access_token = await token_manager.get_valid_access_token(session, target_shop_id)
        payload = _build_voucher_payload(
            voucher_code=voucher_code,
            starts_at=starts_at,
            ends_at=ends_at,
            min_basket_idr=settings.reactive_promo_min_basket_idr,
            discount_pct=discount_pct,
        )
        resp = await client.add_voucher(
            access_token=access_token,
            shop_id=target_shop_id,
            payload=payload,
        )
        voucher_id = resp.get("response", {}).get("voucher_id")
        status = "active"

    promo_run = PromoRun(
        shop_id=target_shop_id,
        voucher_id=voucher_id,
        voucher_code=voucher_code,
        status=status,
        discount_pct=discount_pct,
        min_basket_idr=settings.reactive_promo_min_basket_idr,
        estimated_margin_after_pct=margin_after,
        reason=f"Toko dingin ({hours_idle if hours_idle is not None else 'belum ada'} jam tanpa order).",
        starts_at=starts_at,
        ends_at=ends_at,
    )
    session.add(promo_run)
    await session.commit()
    await session.refresh(promo_run)

    return PromoEvaluation(
        should_trigger=True,
        safe_margin_ok=True,
        hours_since_last_order=hours_idle,
        baseline_margin_pct=baseline_margin,
        estimated_margin_after_pct=margin_after,
        recommended_discount_pct=discount_pct,
        reason=(
            f"Micro-voucher {voucher_code} ({discount_pct}%, durasi {settings.reactive_promo_duration_hours} jam) "
            f"berstatus '{status}'. Estimasi margin setelah promo: {margin_after}%."
        ),
        promo_run=promo_run,
    )


async def stop_active_promos(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    shop_id: Optional[int] = None,
) -> list[str]:
    """Tombol darurat (/promo_off): akhiri semua voucher reaktif yang masih aktif."""
    target_shop_id = shop_id or settings.shopee_shop_id
    stmt = select(PromoRun).where(
        PromoRun.shop_id == target_shop_id,
        PromoRun.status == "active",
    )
    runs = (await session.execute(stmt)).scalars().all()
    if not runs:
        return []

    access_token = await token_manager.get_valid_access_token(session, target_shop_id)
    now = datetime.now(timezone.utc)
    ended_codes: list[str] = []
    for run in runs:
        if run.voucher_id:
            starts_at = run.starts_at
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=timezone.utc)
            if starts_at > now:
                # Voucher belum mulai (upcoming) -> Shopee mewajibkan delete_voucher
                try:
                    await client.delete_voucher(
                        access_token=access_token,
                        shop_id=target_shop_id,
                        voucher_id=int(run.voucher_id),
                    )
                except ShopeeAPIError:
                    await client.end_voucher(
                        access_token=access_token,
                        shop_id=target_shop_id,
                        voucher_id=int(run.voucher_id),
                    )
            else:
                try:
                    await client.end_voucher(
                        access_token=access_token,
                        shop_id=target_shop_id,
                        voucher_id=int(run.voucher_id),
                    )
                except ShopeeAPIError as exc:
                    if "end_voucher_status_error" in exc.error:
                        await client.delete_voucher(
                            access_token=access_token,
                            shop_id=target_shop_id,
                            voucher_id=int(run.voucher_id),
                        )
                    else:
                        raise
        run.status = "ended_manual"
        ended_codes.append(run.voucher_code)

    await session.commit()
    logger.info("Promo reaktif dihentikan manual: %s", ended_codes)
    return ended_codes


async def activate_recommended_promo(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    promo_run_id: int,
) -> PromoActionResult:
    """Aktifkan PromoRun berstatus 'recommended' menjadi 'active' secara idempoten."""
    stmt = select(PromoRun).where(PromoRun.id == promo_run_id)
    run = (await session.execute(stmt)).scalar_one_or_none()
    if run is None:
        return PromoActionResult(
            ok=False,
            already_processed=False,
            status="not_found",
            message=f"Rekomendasi promo #{promo_run_id} tidak ditemukan.",
            promo_run=None,
        )

    if run.status != "recommended":
        return PromoActionResult(
            ok=False,
            already_processed=True,
            status=run.status,
            message=f"Promo {run.voucher_code} sudah diproses sebelumnya (status: {run.status}).",
            promo_run=run,
        )

    now = datetime.now(timezone.utc)
    starts_at = run.starts_at
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    ends_at = run.ends_at
    if ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    if starts_at <= now:
        starts_at = now + timedelta(minutes=2)
        ends_at = starts_at + timedelta(hours=settings.reactive_promo_duration_hours)

    access_token = await token_manager.get_valid_access_token(session, run.shop_id)
    payload = _build_voucher_payload(
        voucher_code=run.voucher_code,
        starts_at=starts_at,
        ends_at=ends_at,
        min_basket_idr=int(run.min_basket_idr),
        discount_pct=float(run.discount_pct),
    )
    resp = await client.add_voucher(
        access_token=access_token,
        shop_id=run.shop_id,
        payload=payload,
    )
    run.voucher_id = resp.get("response", {}).get("voucher_id")
    run.status = "active"
    run.starts_at = starts_at
    run.ends_at = ends_at
    await session.commit()
    await session.refresh(run)

    logger.info(
        "Promo reaktif disetujui & diaktifkan: id=%s code=%s voucher_id=%s",
        run.id,
        run.voucher_code,
        run.voucher_id,
    )
    return PromoActionResult(
        ok=True,
        already_processed=False,
        status=run.status,
        message=(
            f"Voucher <b>{run.voucher_code}</b> ({run.discount_pct}%) berhasil diaktifkan di Shopee "
            f"(ID <code>{run.voucher_id}</code>). Gunakan /promo_off kapan saja untuk menghentikan."
        ),
        promo_run=run,
    )


async def dismiss_recommended_promo(
    session: AsyncSession,
    *,
    promo_run_id: int,
) -> PromoActionResult:
    """Tandai PromoRun berstatus 'recommended' sebagai 'dismissed' secara idempoten."""
    stmt = select(PromoRun).where(PromoRun.id == promo_run_id)
    run = (await session.execute(stmt)).scalar_one_or_none()
    if run is None:
        return PromoActionResult(
            ok=False,
            already_processed=False,
            status="not_found",
            message=f"Rekomendasi promo #{promo_run_id} tidak ditemukan.",
            promo_run=None,
        )

    if run.status != "recommended":
        return PromoActionResult(
            ok=False,
            already_processed=True,
            status=run.status,
            message=f"Promo {run.voucher_code} sudah diproses sebelumnya (status: {run.status}).",
            promo_run=run,
        )

    run.status = "dismissed"
    await session.commit()
    await session.refresh(run)

    logger.info("Promo reaktif diabaikan admin: id=%s code=%s", run.id, run.voucher_code)
    return PromoActionResult(
        ok=True,
        already_processed=False,
        status=run.status,
        message=f"Rekomendasi promo <b>{run.voucher_code}</b> diabaikan (status: dismissed).",
        promo_run=run,
    )
