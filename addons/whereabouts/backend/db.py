"""Async SQLite engine setup, WAL pragmas and Alembic migration runner."""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from .models import Base

log = logging.getLogger("whereabouts.db")


def make_engine(async_db_url: str) -> AsyncEngine:
    engine = create_async_engine(async_db_url, future=True)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):  # pragma: no cover - driver hook
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    return engine


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


def run_migrations(db_path: str) -> None:
    """Apply Alembic migrations up to head (synchronous; call at startup / in tests)."""
    from alembic import command
    from alembic.config import Config

    migrations_dir = Path(__file__).resolve().parent / "migrations"
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir))
    cfg.set_main_option("sqlalchemy.url", "sqlite:///" + db_path.replace("\\", "/"))
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(cfg, "head")


async def create_all_for_tests(engine: AsyncEngine) -> None:
    """Fallback used only if migrations are unavailable (tests use run_migrations instead)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
