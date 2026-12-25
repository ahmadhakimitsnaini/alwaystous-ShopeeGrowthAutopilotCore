"""Tests untuk migrasi database Alembic (upgrade head & downgrade base)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

EXPECTED_PHASE1_TABLES = {
    "shop_credentials",
    "product_hpp",
    "order_profit_records",
    "boost_logs",
    "promo_runs",
    "webhook_events",
}


def _list_tables(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {row[0] for row in rows}


def test_alembic_upgrade_and_downgrade_phase1_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_test.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path}")

    command.upgrade(cfg, "head")
    tables_after_upgrade = _list_tables(db_path)
    assert EXPECTED_PHASE1_TABLES.issubset(tables_after_upgrade)
    assert "alembic_version" in tables_after_upgrade

    command.downgrade(cfg, "base")
    tables_after_downgrade = _list_tables(db_path)
    assert EXPECTED_PHASE1_TABLES.isdisjoint(tables_after_downgrade)

    # Upgrade ulang untuk memastikan migrasi idempoten/reproducible
    command.upgrade(cfg, "head")
    assert EXPECTED_PHASE1_TABLES.issubset(_list_tables(db_path))


def test_legacy_sqlite_database_is_upgraded_without_losing_hpp(tmp_path: Path) -> None:
    import asyncio
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.db.session import init_db

    db_path = tmp_path / "legacy.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001_initial_phase1")
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE alembic_version")
        conn.execute("""
            INSERT INTO product_hpp (
                item_id, model_id, sku_code, product_name, hpp_idr,
                selling_price_idr, boost_priority, boost_enabled, updated_at
            ) VALUES (42, 0, '', 'Legacy product', 0, 10000, 0, 1, CURRENT_TIMESTAMP)
        """)
        conn.execute("""
            INSERT INTO promo_runs (
                shop_id, voucher_code, status, discount_pct, min_basket_idr,
                estimated_margin_after_pct, reason, starts_at, ends_at, created_at
            ) VALUES (10, 'OLD01', 'recommended', 5, 10000, 20, '', CURRENT_TIMESTAMP,
                      CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)

    async def migrate() -> None:
        engine = create_async_engine(url)
        try:
            await init_db(engine)
            await init_db(engine)
        finally:
            await engine.dispose()

    asyncio.run(migrate())
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT hpp_idr, zero_hpp_confirmed FROM product_hpp").fetchone() == (0, 0)
        assert conn.execute("SELECT voucher_code FROM promo_runs").fetchone() == ("OLD01",)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0005_publish_checkpoints",)
