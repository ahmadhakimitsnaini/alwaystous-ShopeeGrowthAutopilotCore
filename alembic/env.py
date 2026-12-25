"""Alembic async environment untuk AlwaysToUs (SQLite aiosqlite & PostgreSQL asyncpg)."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.config import get_settings
from app.db.models import Base

config = context.config

if config.config_file_name is not None and "connection" not in config.attributes:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    if x_args.get("db_url"):
        return str(x_args["db_url"])
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured:
        return configured
    return get_settings().database_url


def run_migrations_offline() -> None:
    """Jalankan migrasi dalam mode offline (menghasilkan SQL tanpa koneksi DB)."""
    url = _resolve_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    if connection.dialect.name == "sqlite" and config.attributes.get("adopt_legacy_sqlite"):
        tables = set(sa.inspect(connection).get_table_names())
        legacy_tables = {"shop_credentials", "product_hpp", "order_profit_records",
                         "boost_logs", "promo_runs", "webhook_events"}
        if "alembic_version" not in tables and tables.intersection(legacy_tables):
            if not legacy_tables.issubset(tables):
                raise RuntimeError("Skema SQLite lama tidak lengkap. Periksa backup sebelum migrasi.")
            config.attributes["legacy_detected"] = True
            return
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    url = _resolve_database_url()
    section = config.get_section(config.config_ini_section, {}) or {}
    section["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Jalankan migrasi dalam mode online async."""
    connection = config.attributes.get("connection")
    if connection is None:
        asyncio.run(run_async_migrations())
    else:
        do_run_migrations(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
