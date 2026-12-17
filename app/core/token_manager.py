"""Manajemen siklus OAuth token Shopee dengan enkripsi at-rest dan proteksi race condition."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.security import TokenCipher
from app.core.shopee_client import ShopeeClient
from app.db.models import ShopCredential

logger = logging.getLogger(__name__)
REFRESH_BUFFER_SECONDS = 900  # Refresh otomatis 15 menit sebelum kadaluarsa
TOKEN_REFRESH_LOCK_TTL_SECONDS = 30


class TokenNotFoundError(RuntimeError):
    """Belum ada token OAuth tersimpan untuk shop_id yang diminta."""


class TokenManager:
    """Mengelola simpan, muat, dan auto-refresh token OAuth per toko."""

    _locks: dict[int, asyncio.Lock] = {}

    def __init__(
        self,
        settings: Settings,
        client: ShopeeClient,
        cipher: Optional[TokenCipher] = None,
        redis_client: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.cipher = cipher or TokenCipher(settings.token_encryption_key)
        self._redis_client = redis_client

    @classmethod
    def _get_lock(cls, shop_id: int) -> asyncio.Lock:
        lock = cls._locks.get(shop_id)
        if lock is None:
            lock = asyncio.Lock()
            cls._locks[shop_id] = lock
        return lock

    @asynccontextmanager
    async def _acquire_refresh_lock(self, shop_id: int) -> AsyncIterator[None]:
        """Ambil Redis distributed lock saat USE_REDIS_QUEUE=True, atau fallback ke asyncio.Lock."""
        if not self.settings.use_redis_queue:
            async with self._get_lock(shop_id):
                yield
            return

        created_client = False
        redis_client = self._redis_client
        redis_lock = None
        lock_name = f"lock:shopee:token:{shop_id}"

        try:
            if redis_client is None:
                import redis.asyncio as aioredis

                redis_client = aioredis.from_url(self.settings.redis_url)
                created_client = True

            redis_lock = redis_client.lock(
                lock_name,
                timeout=TOKEN_REFRESH_LOCK_TTL_SECONDS,
                blocking_timeout=TOKEN_REFRESH_LOCK_TTL_SECONDS,
            )
            acquired = await redis_lock.acquire(blocking=True)
            if not acquired:
                raise TimeoutError(f"Timeout menunggu Redis lock refresh token: {lock_name}")
        except TimeoutError:
            if created_client and redis_client is not None:
                await redis_client.aclose()
            raise
        except Exception:
            logger.warning(
                "Redis distributed lock tidak tersedia (%s); fallback ke asyncio.Lock lokal.",
                lock_name,
                exc_info=True,
            )
            if created_client and redis_client is not None:
                try:
                    await redis_client.aclose()
                except Exception:
                    pass
            async with self._get_lock(shop_id):
                yield
            return

        try:
            yield
        finally:
            try:
                await redis_lock.release()
            except Exception:
                logger.warning("Gagal melepas Redis lock %s (mungkin sudah kedaluwarsa).", lock_name)
            if created_client and redis_client is not None:
                await redis_client.aclose()

    async def exchange_code(
        self,
        session: AsyncSession,
        *,
        code: str,
        shop_id: int,
        shop_name: Optional[str] = None,
    ) -> ShopCredential:
        """Tukar authorization code dari callback OAuth menjadi access & refresh token."""
        data = await self.client.get_access_token_by_code(code=code, shop_id=shop_id)
        return await self._upsert_credential(
            session=session,
            shop_id=shop_id,
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            expire_in=int(data.get("expire_in", 14400)),
            shop_name=shop_name,
        )

    async def get_valid_access_token(
        self,
        session: AsyncSession,
        shop_id: int,
    ) -> str:
        """Ambil access_token valid; otomatis refresh jika mendekati kadaluarsa."""
        cred = await self._fetch_credential(session, shop_id)
        if cred is None:
            raise TokenNotFoundError(
                f"Token OAuth untuk shop_id={shop_id} belum ditemukan. "
                "Lakukan otorisasi melalui /oauth/authorize-url terlebih dahulu."
            )

        now = datetime.now(timezone.utc)
        expires_at = self._ensure_utc(cred.access_token_expires_at)
        if expires_at - now > timedelta(seconds=REFRESH_BUFFER_SECONDS):
            return self.cipher.decrypt(cred.access_token_enc)

        # Kunci per shop_id (Redis distributed lock / asyncio.Lock) + double-checked locking
        async with self._acquire_refresh_lock(shop_id):
            session.expire_all()
            cred = await self._fetch_credential(session, shop_id)
            if cred is None:
                raise TokenNotFoundError(
                    f"Token OAuth untuk shop_id={shop_id} belum ditemukan."
                )
            now = datetime.now(timezone.utc)
            expires_at = self._ensure_utc(cred.access_token_expires_at)
            if expires_at - now > timedelta(seconds=REFRESH_BUFFER_SECONDS):
                return self.cipher.decrypt(cred.access_token_enc)

            current_refresh_token = self.cipher.decrypt(cred.refresh_token_enc)
            refreshed = await self.client.refresh_access_token(
                refresh_token=current_refresh_token,
                shop_id=shop_id,
            )
            updated = await self._upsert_credential(
                session=session,
                shop_id=shop_id,
                access_token=refreshed["access_token"],
                refresh_token=refreshed["refresh_token"],
                expire_in=int(refreshed.get("expire_in", 14400)),
                shop_name=cred.shop_name,
            )
            return self.cipher.decrypt(updated.access_token_enc)

    async def get_token_status(
        self,
        session: AsyncSession,
        shop_id: int,
    ) -> Optional[dict[str, object]]:
        cred = await self._fetch_credential(session, shop_id)
        if cred is None:
            return None
        now = datetime.now(timezone.utc)
        expires_at = self._ensure_utc(cred.access_token_expires_at)
        remaining_sec = max(0, int((expires_at - now).total_seconds()))
        return {
            "shop_id": cred.shop_id,
            "shop_name": cred.shop_name,
            "access_token_expires_at": expires_at.isoformat(),
            "remaining_seconds": remaining_sec,
            "needs_refresh": remaining_sec <= REFRESH_BUFFER_SECONDS,
        }

    async def _fetch_credential(
        self,
        session: AsyncSession,
        shop_id: int,
    ) -> Optional[ShopCredential]:
        stmt = select(ShopCredential).where(ShopCredential.shop_id == shop_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _upsert_credential(
        self,
        *,
        session: AsyncSession,
        shop_id: int,
        access_token: str,
        refresh_token: str,
        expire_in: int,
        shop_name: Optional[str] = None,
    ) -> ShopCredential:
        now = datetime.now(timezone.utc)
        access_expires_at = now + timedelta(seconds=expire_in)
        refresh_expires_at = now + timedelta(days=30)

        cred = await self._fetch_credential(session, shop_id)
        if cred is None:
            cred = ShopCredential(
                shop_id=shop_id,
                shop_name=shop_name,
                access_token_enc=self.cipher.encrypt(access_token),
                refresh_token_enc=self.cipher.encrypt(refresh_token),
                access_token_expires_at=access_expires_at,
                refresh_token_expires_at=refresh_expires_at,
            )
            session.add(cred)
        else:
            if shop_name:
                cred.shop_name = shop_name
            cred.access_token_enc = self.cipher.encrypt(access_token)
            cred.refresh_token_enc = self.cipher.encrypt(refresh_token)
            cred.access_token_expires_at = access_expires_at
            cred.refresh_token_expires_at = refresh_expires_at

        await session.commit()
        await session.refresh(cred)
        return cred

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
