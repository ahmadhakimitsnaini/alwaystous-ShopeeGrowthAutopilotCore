"""Modul 4: Notifikasi & Pusat Kendali Harian via Telegram Bot (aiogram v3)."""

from __future__ import annotations

import io
import logging
import secrets
from typing import Any, Optional

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.session import get_session_factory
from app.modules.boost_scheduler import run_auto_boost
from app.modules.catalog_sync import sync_shop_products
from app.modules.product_publisher import (
    ProductPublishInput,
    ProductPublishValidationError,
    ProductTierInput,
    ProductVariantInput,
    publish_single_product,
    validate_product_margin,
)
from app.modules.profit_radar import get_profit_summary, upsert_product_hpp
from app.modules.reactive_promo import (
    activate_recommended_promo,
    dismiss_recommended_promo,
    evaluate_and_maybe_launch_reactive_promo,
    stop_active_promos,
)

logger = logging.getLogger(__name__)


def build_promo_approval_keyboard(promo_run_id: int) -> InlineKeyboardMarkup:
    """Bangun Inline Keyboard persetujuan promo reaktif semi-otomatis."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Setuju Aktifkan Voucher",
                    callback_data=f"promo:approve:{promo_run_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Abaikan",
                    callback_data=f"promo:dismiss:{promo_run_id}",
                ),
            ]
        ]
    )


def build_promo_approval_markup_dict(promo_run_id: int) -> dict[str, Any]:
    """Representasi JSON reply_markup untuk TelegramNotifier HTTP API."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": "✅ Setuju Aktifkan Voucher",
                    "callback_data": f"promo:approve:{promo_run_id}",
                },
                {
                    "text": "❌ Abaikan",
                    "callback_data": f"promo:dismiss:{promo_run_id}",
                },
            ]
        ]
    }


def build_upload_confirm_keyboard(draft_token: str) -> InlineKeyboardMarkup:
    """Bangun Inline Keyboard konfirmasi upload produk baru (default aman UNLIST)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📝 Upload Draf (UNLIST)",
                    callback_data=f"upload:unlist:{draft_token}",
                ),
                InlineKeyboardButton(
                    text="🚀 Upload & Tayangkan",
                    callback_data=f"upload:normal:{draft_token}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ Batal",
                    callback_data=f"upload:cancel:{draft_token}",
                ),
            ],
        ]
    )


def parse_telegram_upload_caption(caption: str) -> ProductPublishInput:
    """Parse caption foto Telegram format:
    Baris 1: /upload <hpp> <harga_jual> <stok> <berat_kg> <nama_produk>
    Baris opsional:
      deskripsi: ...
      varian: S,M,L
      template: fashion_kaos
      kategori: 100352
      sku: KAOS-01
    """
    lines = [ln.strip() for ln in (caption or "").splitlines() if ln.strip()]
    if not lines:
        raise ProductPublishValidationError("Caption /upload kosong.")

    header_parts = lines[0].split(maxsplit=5)
    if len(header_parts) < 6 or not header_parts[0].lower().startswith("/upload"):
        raise ProductPublishValidationError(
            "Format: /upload <hpp> <harga_jual> <stok> <berat_kg> <nama_produk>"
        )

    try:
        hpp_idr = float(header_parts[1])
        selling_price_idr = float(header_parts[2])
        stock = int(header_parts[3])
        weight_kg = float(header_parts[4])
    except ValueError as exc:
        raise ProductPublishValidationError(
            "Pastikan hpp, harga_jual, stok, dan berat_kg berupa angka valid."
        ) from exc

    product_name = header_parts[5].strip()
    description = f"{product_name} - Produk original AlwaysToUs siap kirim."
    template_key = ""
    sku_code = ""
    category_id: Optional[int] = None
    variant_options: list[str] = []

    for extra_line in lines[1:]:
        if ":" not in extra_line:
            continue
        key, val = extra_line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if not val:
            continue
        if key in {"deskripsi", "desc", "description"}:
            description = val
        elif key in {"template", "tpl"}:
            template_key = val
        elif key in {"sku", "sku_code"}:
            sku_code = val
        elif key in {"kategori", "category", "category_id"} and val.isdigit():
            category_id = int(val)
        elif key in {"varian", "variant", "ukuran"}:
            variant_options = [v.strip() for v in val.split(",") if v.strip()]

    tiers: list[ProductTierInput] = []
    variants: list[ProductVariantInput] = []
    if variant_options:
        tiers.append(ProductTierInput(name="Varian", options=variant_options))
        for opt in variant_options:
            variants.append(
                ProductVariantInput(
                    tier_values=[opt],
                    sku_code=f"{sku_code}-{opt}".strip("-"),
                    hpp_idr=hpp_idr,
                    selling_price_idr=selling_price_idr,
                    stock=stock,
                )
            )

    return ProductPublishInput(
        product_name=product_name,
        description=description,
        hpp_idr=hpp_idr,
        selling_price_idr=selling_price_idr,
        stock=stock,
        weight_kg=weight_kg,
        category_id=category_id,
        template_key=template_key,
        sku_code=sku_code,
        item_status="UNLIST",
        tiers=tiers,
        variants=variants,
    )


class TelegramNotifier:
    """Pengirim pesan satu arah ringan via Telegram Bot HTTP API."""

    def __init__(self, settings: Settings) -> None:
        self.token = settings.telegram_bot_token.strip()
        self.chat_id = settings.telegram_admin_chat_id.strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.chat_id)

    async def send(
        self,
        text: str,
        *,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> bool:
        if not self.is_configured:
            logger.debug("Telegram belum dikonfigurasi; pesan dilewati.")
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Gagal mengirim notifikasi Telegram (%s).", type(exc).__name__)
            return False


def build_telegram_dispatcher(settings: Settings) -> Dispatcher:
    """Bangun Dispatcher aiogram v3 untuk perintah interaktif admin toko."""
    dp = Dispatcher()
    router = Router()
    admin_chat_id = settings.telegram_admin_chat_id.strip()
    pending_uploads: dict[str, tuple[str, ProductPublishInput]] = {}

    def _is_admin_chat_id(chat_id: Optional[int]) -> bool:
        if not admin_chat_id:
            return True
        return chat_id is not None and str(chat_id) == admin_chat_id

    def _is_admin(message: Message) -> bool:
        return _is_admin_chat_id(message.chat.id if message.chat else None)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        if not _is_admin(message):
            return
        await message.answer(
            "<b>AlwaysToUs — Shopee Growth Autopilot</b>\n\n"
            "Perintah tersedia:\n"
            "• /status — Cek status token OAuth & koneksi toko\n"
            "• /sync_products — Tarik daftar SKU Shopee ke tabel HPP\n"
            "• /upload_help — Panduan upload produk baru langsung dari foto Telegram\n"
            "• /boost — Jalankan Auto-Boost 5 SKU sekarang\n"
            "• /profit [hari] — Ringkasan omzet & laba bersih (default 1 hari)\n"
            "• /hpp &lt;item_id&gt; &lt;hpp&gt; &lt;harga_jual&gt; &lt;nama&gt; — Simpan HPP produk\n"
            "• /promo_check — Evaluasi apakah toko butuh promo reaktif\n"
            "• /promo_off — Tombol darurat hentikan semua promo reaktif aktif",
            parse_mode="HTML",
        )

    @router.message(Command("upload_help"))
    async def cmd_upload_help(message: Message) -> None:
        if not _is_admin(message):
            return
        await message.answer(
            "<b>Panduan Upload Produk Baru via Telegram</b>\n\n"
            "Kirim <b>Foto Produk</b> dengan caption:\n"
            "<code>/upload &lt;hpp&gt; &lt;harga_jual&gt; &lt;stok&gt; &lt;berat_kg&gt; &lt;nama_produk&gt;</code>\n\n"
            "Baris opsional di bawahnya:\n"
            "<code>deskripsi: Kaos katun combed 30s adem</code>\n"
            "<code>varian: S,M,L,XL</code>\n"
            "<code>template: fashion_kaos</code>\n"
            "<code>kategori: 100352</code>\n\n"
            "Bot akan mengecek <b>Margin Guard</b> lalu menampilkan tombol konfirmasi "
            "<b>Upload Draf (UNLIST)</b> atau <b>Tayangkan (NORMAL)</b>.",
            parse_mode="HTML",
        )

    @router.message(F.photo, F.caption.startswith("/upload"))
    async def handle_photo_upload_draft(message: Message) -> None:
        if not _is_admin(message):
            return
        try:
            draft = parse_telegram_upload_caption(message.caption or "")
        except Exception as exc:
            await message.answer(
                f"Format upload belum valid: <code>{exc}</code>\nGunakan /upload_help untuk contoh.",
                parse_mode="HTML",
            )
            return

        is_safe, est_margin = validate_product_margin(
            hpp_idr=draft.hpp_idr,
            selling_price_idr=draft.selling_price_idr,
            min_safe_margin_pct=settings.min_safe_margin_pct,
        )
        if not is_safe:
            await message.answer(
                f"🛑 <b>Ditolak Margin Guard</b>\n"
                f"Produk: <b>{draft.product_name}</b>\n"
                f"Estimasi margin bersih: <b>{est_margin}%</b> "
                f"(di bawah batas aman {settings.min_safe_margin_pct}%).\n"
                "Naikkan harga jual sebelum mengunggah produk.",
                parse_mode="HTML",
            )
            return

        file_id = message.photo[-1].file_id
        token = secrets.token_hex(5)
        pending_uploads[token] = (file_id, draft)

        variant_info = (
            f"\nVarian: <code>{', '.join(draft.tiers[0].options)}</code>"
            if draft.tiers
            else ""
        )
        await message.answer(
            f"📦 <b>Preview Upload Produk Baru</b>\n"
            f"Nama: <b>{draft.product_name}</b>\n"
            f"HPP: Rp{draft.hpp_idr:,.0f} | Harga Jual: <b>Rp{draft.selling_price_idr:,.0f}</b>\n"
            f"Est. Margin Bersih: <b>{est_margin}%</b>\n"
            f"Stok: {draft.stock} | Berat: {draft.weight_kg} kg"
            f"{variant_info}\n\n"
            "Pilih mode publikasi:",
            parse_mode="HTML",
            reply_markup=build_upload_confirm_keyboard(token),
        )

    @router.callback_query(F.data.startswith("upload:"))
    async def cb_upload_confirm(callback: CallbackQuery) -> None:
        chat_id = (
            callback.message.chat.id
            if callback.message and callback.message.chat
            else (callback.from_user.id if callback.from_user else None)
        )
        if not _is_admin_chat_id(chat_id):
            return

        parts = (callback.data or "").split(":")
        if len(parts) != 3 or parts[1] not in {"unlist", "normal", "cancel"}:
            await callback.answer("Aksi upload tidak valid.", show_alert=True)
            return

        action, token = parts[1], parts[2]
        entry = pending_uploads.pop(token, None)
        if entry is None:
            await callback.answer("Draft upload sudah diproses atau kedaluwarsa.", show_alert=True)
            return

        if action == "cancel":
            if callback.message is not None:
                await callback.message.edit_text(
                    "❌ Upload produk dibatalkan.",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            await callback.answer("Dibatalkan.")
            return

        file_id, draft = entry
        draft = draft.model_copy(
            update={"item_status": "NORMAL" if action == "normal" else "UNLIST"}
        )

        buf = io.BytesIO()
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            if callback.bot is None:
                raise RuntimeError("Instance bot tidak tersedia untuk mengunduh foto.")
            await callback.bot.download(file_id, destination=buf)
            img_bytes = buf.getvalue()

            async with factory() as session:
                tm = TokenManager(settings, client)
                res = await publish_single_product(
                    session,
                    settings,
                    client,
                    tm,
                    draft,
                    image_blobs=[(f"{token}.jpg", img_bytes)],
                )

            if callback.message is not None:
                await callback.message.edit_text(
                    f"✅ <b>Produk Berhasil Di-upload ke Shopee</b>\n"
                    f"Nama: <b>{res.product_name}</b>\n"
                    f"Item ID: <code>{res.item_id}</code>\n"
                    f"Status: <b>{res.item_status}</b>\n"
                    f"Est. Margin Bersih: <b>{res.estimated_margin_pct}%</b>\n"
                    f"HPP tersimpan otomatis: {res.hpp_saved_count} record",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            await callback.answer("Produk berhasil di-upload!")
        except Exception as exc:
            if callback.message is not None:
                await callback.message.edit_text(
                    f"⚠️ Gagal upload produk: <code>{exc}</code>",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            await callback.answer("Upload gagal.", show_alert=True)
        finally:
            await client.aclose()

    @router.message(Command("sync_products"))
    async def cmd_sync_products(message: Message) -> None:
        if not _is_admin(message):
            return
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                tm = TokenManager(settings, client)
                res = await sync_shop_products(session, settings, client, tm)
                missing_note = (
                    f"\n⚠️ SKU yang HPP-nya masih 0: <code>{res.missing_hpp_item_ids}</code>\n"
                    "Gunakan <code>/hpp &lt;item_id&gt; &lt;hpp&gt; &lt;harga_jual&gt; &lt;nama&gt;</code> untuk melengkapi."
                    if res.missing_hpp_item_ids
                    else "\n✅ Seluruh SKU tersinkron sudah memiliki data HPP."
                )
                await message.answer(
                    f"<b>Sinkronisasi Katalog Selesai</b>\n"
                    f"Total tersinkron: <b>{res.synced_count}</b> SKU "
                    f"(baru: {res.created_count}, diperbarui: {res.updated_count})"
                    f"{missing_note}",
                    parse_mode="HTML",
                )
        except Exception as exc:
            await message.answer(f"Gagal sinkronisasi katalog: <code>{exc}</code>", parse_mode="HTML")
        finally:
            await client.aclose()

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not _is_admin(message):
            return
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                tm = TokenManager(settings, client)
                status = await tm.get_token_status(session, settings.shopee_shop_id)
                if not status:
                    await message.answer(
                        "Toko belum terotorisasi. Buka endpoint <code>/oauth/authorize-url</code> dulu.",
                        parse_mode="HTML",
                    )
                    return
                mins = int(status["remaining_seconds"]) // 60
                await message.answer(
                    f"<b>Status Koneksi Shopee</b>\n"
                    f"Shop ID: <code>{status['shop_id']}</code>\n"
                    f"Sisa masa token: <b>{mins} menit</b>\n"
                    f"Environment: <code>{settings.app_env}</code>",
                    parse_mode="HTML",
                )
        finally:
            await client.aclose()

    @router.message(Command("boost"))
    async def cmd_boost(message: Message) -> None:
        if not _is_admin(message):
            return
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                tm = TokenManager(settings, client)
                res = await run_auto_boost(session, settings, client, tm)
                await message.answer(
                    f"<b>Auto-Boost Selesai</b>\n"
                    f"Berhasil: <code>{res.success_item_ids}</code>\n"
                    f"Cooldown: <code>{res.skipped_in_cooldown}</code>\n"
                    f"Gagal: <code>{len(res.failed_items)}</code>",
                    parse_mode="HTML",
                )
        except Exception as exc:
            await message.answer(f"Gagal Auto-Boost: <code>{exc}</code>", parse_mode="HTML")
        finally:
            await client.aclose()

    @router.message(Command("profit"))
    async def cmd_profit(message: Message) -> None:
        if not _is_admin(message):
            return
        parts = (message.text or "").split()
        days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
        factory = get_session_factory()
        async with factory() as session:
            summary = await get_profit_summary(
                session, shop_id=settings.shopee_shop_id, days=days,
                require_completed=settings.profit_require_completed,
            )
            await message.answer(
                f"<b>Radar Profit ({days} Hari Terakhir)</b>\n"
                f"Order valid: <b>{summary.order_count}</b>\n"
                f"Omzet kotor: Rp{summary.total_gross_idr:,.0f}\n"
                f"Dana escrow: Rp{summary.total_escrow_idr:,.0f}\n"
                f"Total HPP: Rp{summary.total_hpp_idr:,.0f}\n"
                f"<b>Laba terverifikasi: Rp{summary.total_net_profit_idr:,.0f} ({summary.avg_margin_pct}%)</b>\n"
                f"Order tanpa HPP: {summary.orders_missing_hpp}\n"
                f"Order menunggu verifikasi: {summary.pending_order_count} "
                f"(omzet Rp{summary.pending_gross_idr:,.0f})",
                parse_mode="HTML",
            )

    @router.message(Command("hpp"))
    async def cmd_hpp(message: Message) -> None:
        if not _is_admin(message):
            return
        parts = (message.text or "").split(maxsplit=4)
        if len(parts) < 5:
            await message.answer(
                "Format: <code>/hpp &lt;item_id&gt; &lt;hpp_idr&gt; &lt;harga_jual&gt; &lt;nama_produk&gt;</code>",
                parse_mode="HTML",
            )
            return
        try:
            item_id = int(parts[1])
            hpp_idr = float(parts[2])
            selling_price = float(parts[3])
            name = parts[4]
        except ValueError:
            await message.answer("Pastikan item_id, hpp_idr, dan harga_jual berupa angka.")
            return

        factory = get_session_factory()
        async with factory() as session:
            rec = await upsert_product_hpp(
                session,
                item_id=item_id,
                product_name=name,
                hpp_idr=hpp_idr,
                selling_price_idr=selling_price,
            )
            await message.answer(
                f"HPP disimpan untuk <b>{rec.product_name}</b> (ID <code>{rec.item_id}</code>):\n"
                f"Modal: Rp{rec.hpp_idr:,.0f} | Harga Jual: Rp{rec.selling_price_idr:,.0f}",
                parse_mode="HTML",
            )

    @router.message(Command("promo_check"))
    async def cmd_promo_check(message: Message) -> None:
        if not _is_admin(message):
            return
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                tm = TokenManager(settings, client)
                ev = await evaluate_and_maybe_launch_reactive_promo(
                    session, settings, client, tm
                )
                keyboard = (
                    build_promo_approval_keyboard(ev.promo_run.id)
                    if settings.reactive_promo_allow_shop_voucher
                    and ev.promo_run is not None and ev.promo_run.status == "recommended"
                    else None
                )
                await message.answer(
                    f"<b>Evaluasi Promo Reaktif</b>\n"
                    f"Margin baseline: {ev.baseline_margin_pct}%\n"
                    f"Estimasi setelah diskon: {ev.estimated_margin_after_pct}%\n"
                    f"Status: {ev.reason}",
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
        except Exception as exc:
            await message.answer(f"Gagal evaluasi promo: <code>{exc}</code>", parse_mode="HTML")
        finally:
            await client.aclose()

    @router.callback_query(F.data.startswith("promo:"))
    async def cb_promo_action(callback: CallbackQuery) -> None:
        chat_id = (
            callback.message.chat.id
            if callback.message and callback.message.chat
            else (callback.from_user.id if callback.from_user else None)
        )
        if not _is_admin_chat_id(chat_id):
            return

        raw_data = callback.data or ""
        parts = raw_data.split(":")
        if len(parts) != 3 or parts[1] not in {"approve", "dismiss"} or not parts[2].isdigit():
            await callback.answer("Aksi promo tidak valid.", show_alert=True)
            return

        action = parts[1]
        promo_run_id = int(parts[2])
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                if action == "approve":
                    tm = TokenManager(settings, client)
                    res = await activate_recommended_promo(
                        session, settings, client, tm, promo_run_id=promo_run_id
                    )
                else:
                    res = await dismiss_recommended_promo(session, promo_run_id=promo_run_id)

            if callback.message is not None:
                await callback.message.edit_text(
                    res.message,
                    parse_mode="HTML",
                    reply_markup=None,
                )
            await callback.answer(
                "Berhasil diproses." if res.ok else res.message[:180],
                show_alert=not res.ok,
            )
        except Exception as exc:
            await callback.answer(f"Gagal memproses promo: {exc}"[:180], show_alert=True)
        finally:
            await client.aclose()

    @router.message(Command("promo_off"))
    async def cmd_promo_off(message: Message) -> None:
        if not _is_admin(message):
            return
        factory = get_session_factory()
        client = ShopeeClient(settings)
        try:
            async with factory() as session:
                tm = TokenManager(settings, client)
                ended = await stop_active_promos(session, settings, client, tm)
                if not ended:
                    await message.answer("Tidak ada promo reaktif yang sedang aktif.")
                else:
                    await message.answer(f"Promo reaktif dihentikan: <code>{ended}</code>", parse_mode="HTML")
        except Exception as exc:
            await message.answer(f"Penghentian promo belum terkonfirmasi. {exc}")
        finally:
            await client.aclose()

    dp.include_router(router)
    return dp


async def run_telegram_polling(settings: Settings) -> None:
    """Jalankan konsumen pesan dan callback Telegram."""
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum diisi di .env")
    bot = Bot(token=settings.telegram_bot_token)
    dp = build_telegram_dispatcher(settings)
    await dp.start_polling(bot)
