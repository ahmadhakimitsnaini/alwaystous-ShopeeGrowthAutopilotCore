from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings, get_settings


def build_engine(settings: Settings | None = None) -> AsyncEngine:
    cfg = settings or get_settings()
    cfg.ensure_local_data_dir()
    connect_args = {}
    if cfg.database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
    return create_async_engine(
        cfg.database_url,
        echo=False,
        future=True,
        connect_args=connect_args,
    )


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = build_engine()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def init_db(engine: AsyncEngine | None = None) -> None:
    target_engine = engine or get_engine()
    async with target_engine.begin() as conn:
        await conn.run_sync(_upgrade_schema)


def _upgrade_schema(connection: Connection) -> None:
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.attributes.update(connection=connection, adopt_legacy_sqlite=True)
    command.upgrade(cfg, "head")
    if cfg.attributes.pop("legacy_detected", False):
        cfg.attributes.pop("adopt_legacy_sqlite")
        command.stamp(cfg, "0001_initial_phase1")
        command.upgrade(cfg, "head")


async def get_db_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session
