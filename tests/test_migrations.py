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
