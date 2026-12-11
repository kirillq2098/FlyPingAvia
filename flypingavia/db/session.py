from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import sys

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from flypingavia.config import get_settings
from flypingavia.db.models import Base

_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_test_database_root: Path | None = None


def _guard_test_database(database_url) -> None:
    """Never open a live application DB from pytest, even with bad settings."""
    if "pytest" not in sys.modules:
        return
    url = make_url(database_url)
    if _test_database_root is None:
        raise RuntimeError("Test database root not initialized")
    if url.drivername != "sqlite+aiosqlite" or url.query:
        raise RuntimeError("Tests require an isolated SQLite database")
    if url.database == ":memory:":
        return
    if not url.database:
        raise RuntimeError("Missing test database path")
    path = Path(url.database)
    if not path.is_absolute() or not path.resolve().is_relative_to(_test_database_root.resolve()):
        raise RuntimeError("Refusing database outside pytest temporary root")

_SQLITE_WATCH_EXTRA_COLUMNS = {
    "origin_name": "VARCHAR(128)",
    "destination_name": "VARCHAR(128)",
    "origin_search": "TEXT",
    "destination_search": "TEXT",
    "last_origin_airport": "VARCHAR(3)",
    "last_destination_airport": "VARCHAR(3)",
    "return_date": "DATE",
    "adults": "INTEGER DEFAULT 1",
    "children": "INTEGER DEFAULT 0",
    "infants": "INTEGER DEFAULT 0",
    "flexibility_days": "INTEGER DEFAULT 0 NOT NULL",
}

_SQLITE_USER_EXTRA_COLUMNS = {
    "first_start_source": "VARCHAR(64)",
    "last_start_source": "VARCHAR(64)",
    "first_start_at": "DATETIME",
    "last_start_at": "DATETIME",
}


def get_engine():
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        _guard_test_database(settings.database_url)
        _engine = create_async_engine(settings.database_url, echo=False)
        _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    _guard_test_database(_engine.url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _session_factory is not None
    return _session_factory


async def _migrate_sqlite_table(conn, table: str, columns: dict[str, str]) -> None:
    result = await conn.execute(text(f"PRAGMA table_info({table})"))
    existing = {row[1] for row in result.fetchall()}
    for column, col_type in columns.items():
        if column not in existing:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"))


_SQLITE_INCIDENT_EXTRA_COLUMNS = {
    "recovery_notified_at": "DATETIME",
}


async def _migrate_sqlite(conn) -> None:
    await _migrate_sqlite_table(conn, "watches", _SQLITE_WATCH_EXTRA_COLUMNS)
    await _migrate_sqlite_table(conn, "users", _SQLITE_USER_EXTRA_COLUMNS)
    await _migrate_sqlite_table(conn, "system_health_incidents", _SQLITE_INCIDENT_EXTRA_COLUMNS)


async def init_db() -> None:
    """Создаёт таблицы и догоняет колонки на SQLite.

    Явные SQL-миграции:
    - scripts/migrations/001_alert_events.sql
    - scripts/migrations/002_watch_flexibility_days.sql
    - scripts/migrations/003_tg03_user_start_attribution.sql
    - scripts/migrations/004_tg04_watch_sharing.sql
    - scripts/migrations/005_rl03_health_incidents.sql
    - scripts/migrations/006_rl03_recovery_delivery.sql
    - scripts/migrations/007_watch_create_idempotency.sql
    - scripts/migrations/008_beta_flow.sql
    """
    engine = get_engine()
    async with engine.begin() as conn:
        # Beta tables are created only by explicit SQL migration
        # scripts/migrations/008_beta_flow.sql.
        non_beta_tables = [
            t for t in Base.metadata.sorted_tables if not t.name.startswith("beta_")
        ]
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(sync_conn, tables=non_beta_tables)
        )
        if engine.dialect.name == "sqlite":
            await _migrate_sqlite(conn)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
