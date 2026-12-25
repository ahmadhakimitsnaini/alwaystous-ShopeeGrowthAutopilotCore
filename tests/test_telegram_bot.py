"""Mock unit tests untuk Telegram Bot (aiogram v3) tanpa membutuhkan TELEGRAM_BOT_TOKEN asli."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.db.models import Base, OrderProfitRecord, ProductHPP, PromoRun
from app.modules import telegram_bot
from app.modules.catalog_sync import CatalogSyncResult
from app.modules.product_publisher import ProductPublishResult
from app.modules.reactive_promo import PromoActionResult, PromoEvaluation


class _RecordingTelegramSession(BaseSession):
    """Session aiogram tiruan yang merekam semua panggilan Bot API tanpa jaringan."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,
    ) -> Any:
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=len(self.calls),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id or 0), type="private"),
                text=method.text,
            )
        return True

    async def stream_content(self, url: str, headers=None, timeout: int = 30, chunk_size: int = 65536, raise_for_status: bool = True):
        if False:
            yield b""

    async def close(self) -> None:
        return None


def _make_message_update(chat_id: int, text: str, update_id: int = 1) -> Update:
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=chat_id, is_bot=False, first_name="Tester"),
            text=text,
        ),
    )


def _make_callback_update(chat_id: int, data: str, update_id: int = 10) -> Update:
    return Update(
        update_id=update_id,
        callback_query=CallbackQuery(
            id=f"cb-{update_id}",
            from_user=User(id=chat_id, is_bot=False, first_name="Tester"),
            chat_instance="inst-1",
            data=data,
            message=Message(
                message_id=99,
                date=datetime.now(timezone.utc),
                chat=Chat(id=chat_id, type="private"),
                text="Evaluasi Promo Reaktif",
            ),
        ),
    )


@pytest.fixture
def bot_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        shopee_host="https://openplatform.sandbox.test-stable.shopee.sg",
        shopee_partner_id=2000123,
        shopee_partner_key="sandbox_secret",
        shopee_shop_id=555001,
        token_encryption_key=Fernet.generate_key().decode(),
        admin_api_key="test-key",
        telegram_bot_token="123456:FAKE_TOKEN_FOR_CI_ONLY",
        telegram_admin_chat_id="999001",
        reactive_promo_allow_shop_voucher=True,
    )


@pytest.mark.asyncio
async def test_non_admin_messages_and_callbacks_are_ignored(bot_settings: Settings) -> None:
    session = _RecordingTelegramSession()
    bot = Bot(token=bot_settings.telegram_bot_token, session=session)
    dp = telegram_bot.build_telegram_dispatcher(bot_settings)

    # Chat ID bukan admin (999001) -> harus diabaikan tanpa balasan sama sekali
    await dp.feed_update(bot, _make_message_update(chat_id=111222, text="/help", update_id=1))
    await dp.feed_update(bot, _make_message_update(chat_id=111222, text="/profit 7", update_id=2))
    await dp.feed_update(
        bot,
        _make_callback_update(chat_id=111222, data="promo:approve:1", update_id=3),
    )

    assert session.calls == []
    await bot.session.close()


@pytest.mark.asyncio
async def test_admin_commands_help_hpp_profit_sync_and_promo_flow(
    bot_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "tg_bot.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    # Seed 1 order untuk /profit
    async with factory() as db:
        db.add(
            OrderProfitRecord(
                order_sn="ORD-TG-1",
                shop_id=555001,
                order_status="COMPLETED",
                order_created_at=datetime.now(timezone.utc),
                gross_amount_idr=120000.0,
                escrow_amount_idr=110000.0,
                escrow_available=True,
                total_hpp_idr=60000.0,
                net_profit_idr=50000.0,
                margin_pct=41.67,
                hpp_missing=False,
                items_json=[],
            )
        )
        await db.commit()

    monkeypatch.setattr(telegram_bot, "get_session_factory", lambda: factory)

    # Mock sync_shop_products untuk /sync_products
    async def _fake_sync(session, settings, client, tm, **kwargs) -> CatalogSyncResult:
        return CatalogSyncResult(
            shop_id=555001,
            synced_count=3,
            created_count=2,
            updated_count=1,
            missing_hpp_item_ids=[502, 503],
            items=[],
        )

    monkeypatch.setattr(telegram_bot, "sync_shop_products", _fake_sync)

    # Mock evaluate_and_maybe_launch_reactive_promo untuk /promo_check
    recommended_run = PromoRun(
        id=42,
        shop_id=555001,
        voucher_id=None,
        voucher_code="AT121801",
        status="recommended",
        discount_pct=5.0,
        min_basket_idr=50000,
        estimated_margin_after_pct=35.0,
        reason="Toko dingin 40 jam.",
        starts_at=datetime.now(timezone.utc),
        ends_at=datetime.now(timezone.utc),
    )

    async def _fake_eval(session, settings, client, tm, **kwargs) -> PromoEvaluation:
        return PromoEvaluation(
            should_trigger=True,
            safe_margin_ok=True,
            hours_since_last_order=40.0,
            baseline_margin_pct=40.0,
            estimated_margin_after_pct=35.0,
            recommended_discount_pct=5.0,
            reason="Micro-voucher AT121801 berstatus 'recommended'.",
            promo_run=recommended_run,
        )

    approve_calls: list[int] = []
    dismiss_calls: list[int] = []

    async def _fake_approve(session, settings, client, tm, *, promo_run_id: int) -> PromoActionResult:
        approve_calls.append(promo_run_id)
        if len(approve_calls) > 1:
            return PromoActionResult(
                ok=False,
                already_processed=True,
                status="active",
                message="Promo AT121801 sudah diproses (status: active).",
                promo_run=recommended_run,
            )
        return PromoActionResult(
            ok=True,
            already_processed=False,
            status="active",
            message="Voucher AT121801 berhasil diaktifkan (ID 777111).",
            promo_run=recommended_run,
        )

    async def _fake_dismiss(session, *, promo_run_id: int) -> PromoActionResult:
        dismiss_calls.append(promo_run_id)
        return PromoActionResult(
            ok=True,
            already_processed=False,
            status="dismissed",
            message="Rekomendasi promo AT121801 diabaikan.",
            promo_run=recommended_run,
        )

    async def _fake_stop(session, settings, client, tm, **kwargs) -> list[str]:
        return ["AT121801"]

    monkeypatch.setattr(telegram_bot, "evaluate_and_maybe_launch_reactive_promo", _fake_eval)
    monkeypatch.setattr(telegram_bot, "activate_recommended_promo", _fake_approve)
    monkeypatch.setattr(telegram_bot, "dismiss_recommended_promo", _fake_dismiss)
    monkeypatch.setattr(telegram_bot, "stop_active_promos", _fake_stop)

    rec_session = _RecordingTelegramSession()
    bot = Bot(token=bot_settings.telegram_bot_token, session=rec_session)
    dp = telegram_bot.build_telegram_dispatcher(bot_settings)
    admin_id = int(bot_settings.telegram_admin_chat_id)

    # 1. /help
    await dp.feed_update(bot, _make_message_update(admin_id, "/help", update_id=1))
    assert isinstance(rec_session.calls[-1], SendMessage)
    assert "/sync_products" in rec_session.calls[-1].text

    # 2. /hpp (simpan HPP ke DB uji)
    await dp.feed_update(
        bot, _make_message_update(admin_id, "/hpp 501 45000 95000 Kaos Katun", update_id=2)
    )
    assert "Kaos Katun" in rec_session.calls[-1].text

    # 3. /profit
    await dp.feed_update(bot, _make_message_update(admin_id, "/profit 7", update_id=3))
    assert "50,000" in rec_session.calls[-1].text

    # 4. /sync_products
    await dp.feed_update(bot, _make_message_update(admin_id, "/sync_products", update_id=4))
    sync_msg = rec_session.calls[-1].text
    assert "3" in sync_msg
    assert "502" in sync_msg and "503" in sync_msg

    # 5. /promo_check -> wajib menyertakan Inline Keyboard approve & dismiss
    await dp.feed_update(bot, _make_message_update(admin_id, "/promo_check", update_id=5))
    promo_msg = rec_session.calls[-1]
    assert isinstance(promo_msg, SendMessage)
    assert promo_msg.reply_markup is not None
    buttons = [btn for row in promo_msg.reply_markup.inline_keyboard for btn in row]
    callback_datas = [btn.callback_data for btn in buttons]
    assert "promo:approve:42" in callback_datas
    assert "promo:dismiss:42" in callback_datas

    # 6. Callback approve pertama -> memanggil activate_recommended_promo & mengedit pesan (hapus tombol)
    rec_session.calls.clear()
    await dp.feed_update(
        bot, _make_callback_update(admin_id, "promo:approve:42", update_id=6)
    )
    assert approve_calls == [42]
    assert any(isinstance(c, EditMessageText) and c.reply_markup is None for c in rec_session.calls)
    assert any(isinstance(c, AnswerCallbackQuery) for c in rec_session.calls)

    # 7. Callback approve kedua -> tetap aman idempoten & memberi status sudah diproses
    rec_session.calls.clear()
    await dp.feed_update(
        bot, _make_callback_update(admin_id, "promo:approve:42", update_id=7)
    )
    assert any(
        isinstance(c, AnswerCallbackQuery) and "sudah diproses" in (c.text or "")
        for c in rec_session.calls
    )

    # 8. Callback dismiss
    rec_session.calls.clear()
    await dp.feed_update(
        bot, _make_callback_update(admin_id, "promo:dismiss:42", update_id=8)
    )
    assert dismiss_calls == [42]
    assert any(isinstance(c, EditMessageText) and c.reply_markup is None for c in rec_session.calls)

    # 9. /promo_off
    rec_session.calls.clear()
    await dp.feed_update(bot, _make_message_update(admin_id, "/promo_off", update_id=9))
    assert "AT121801" in rec_session.calls[-1].text

    await bot.session.close()
    await engine.dispose()


@pytest.mark.asyncio
async def test_telegram_photo_upload_preview_and_confirm_flow(
    bot_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "tg_upload.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(telegram_bot, "get_session_factory", lambda: factory)

    published_calls: list[tuple[str, str]] = []

    async def _fake_publish(session, settings, client, tm, draft, **kwargs) -> ProductPublishResult:
        published_calls.append((draft.product_name, draft.item_status))
        return ProductPublishResult(
            shop_id=555001,
            item_id=990011,
            item_status=draft.item_status,
            product_name=draft.product_name,
            image_ids=["img_tg_1"],
            model_ids=[],
            estimated_margin_pct=41.5,
            hpp_saved_count=1,
        )

    monkeypatch.setattr(telegram_bot, "publish_single_product", _fake_publish)

    rec_session = _RecordingTelegramSession()
    bot = Bot(token=bot_settings.telegram_bot_token, session=rec_session)

    async def _fake_download(file_id: str, destination=None, **kwargs):
        if destination is not None:
            destination.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        return destination

    monkeypatch.setattr(bot, "download", _fake_download)

    dp = telegram_bot.build_telegram_dispatcher(bot_settings)
    admin_id = int(bot_settings.telegram_admin_chat_id)

    def _photo_update(chat_id: int, caption: str, update_id: int) -> Update:
        return Update(
            update_id=update_id,
            message=Message(
                message_id=update_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=chat_id, type="private"),
                from_user=User(id=chat_id, is_bot=False, first_name="Admin"),
                photo=[
                    PhotoSize(
                        file_id="file_id_hi_res",
                        file_unique_id="uniq_1",
                        width=800,
                        height=800,
                    )
                ],
                caption=caption,
            ),
        )

    # 1. Non-admin kirim foto /upload -> diabaikan tanpa balasan
    await dp.feed_update(
        bot,
        _photo_update(111222, "/upload 40000 95000 10 0.25 Kaos Tes NonAdmin", update_id=20),
    )
    assert rec_session.calls == []

    # 2. Admin kirim foto dengan margin terlalu tipis -> ditolak Margin Guard tanpa tombol upload
    await dp.feed_update(
        bot,
        _photo_update(admin_id, "/upload 85000 95000 10 0.25 Kaos Margin Tipis", update_id=21),
    )
    assert "Ditolak Margin Guard" in rec_session.calls[-1].text
    assert rec_session.calls[-1].reply_markup is None

    # 3. Admin kirim foto valid -> tampil preview + Inline Keyboard konfirmasi
    rec_session.calls.clear()
    await dp.feed_update(
        bot,
        _photo_update(
            admin_id,
            "/upload 40000 95000 10 0.25 Kaos Polos AlwaysToUs\nvarian: M,L",
            update_id=22,
        ),
    )
    preview = rec_session.calls[-1]
    assert isinstance(preview, SendMessage)
    assert preview.reply_markup is not None
    buttons = [btn for row in preview.reply_markup.inline_keyboard for btn in row]
    unlist_cb = next(btn.callback_data for btn in buttons if btn.callback_data.startswith("upload:unlist:"))

    # 4. Klik tombol Upload Draf (UNLIST) -> publish dipanggil sekali dengan UNLIST
    rec_session.calls.clear()
    await dp.feed_update(bot, _make_callback_update(admin_id, unlist_cb, update_id=23))
    assert published_calls == [("Kaos Polos AlwaysToUs", "UNLIST")]
    assert any(
        isinstance(c, EditMessageText) and "990011" in c.text and c.reply_markup is None
        for c in rec_session.calls
    )

    # 5. Klik tombol yang sama kedua kalinya -> idempoten, tidak memanggil publish lagi
    rec_session.calls.clear()
    await dp.feed_update(bot, _make_callback_update(admin_id, unlist_cb, update_id=24))
    assert len(published_calls) == 1
    assert any(
        isinstance(c, AnswerCallbackQuery) and "sudah diproses" in (c.text or "")
        for c in rec_session.calls
    )

    await bot.session.close()
    await engine.dispose()
