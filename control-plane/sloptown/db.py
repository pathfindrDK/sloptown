"""Async SQLAlchemy engine and session helpers."""

from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .config import get_settings

_engine = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def engine():
    global _engine, _sessionmaker
    if _engine is None:
        _engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def sessionmaker() -> async_sessionmaker[AsyncSession]:
    engine()
    assert _sessionmaker is not None
    return _sessionmaker


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, committed by the handler."""
    async with sessionmaker()() as session:
        yield session


ADDED_COLUMNS = [
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS kind varchar NOT NULL DEFAULT 'webapp'",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS public boolean NOT NULL DEFAULT false",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS app_access varchar NOT NULL DEFAULT 'members'",
    # Apps made public before app_access existed (or by a rolled-back control plane).
    "UPDATE projects SET app_access = 'public' WHERE public AND app_access <> 'public'",
    "UPDATE projects SET app_access = 'members' WHERE NOT public AND app_access = 'public'",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS description varchar NOT NULL DEFAULT ''",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS title_state varchar NOT NULL DEFAULT 'set'",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS queue_paused boolean NOT NULL DEFAULT false",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS style varchar",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS palette varchar",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS app_stopped_at timestamptz",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS runtime_image varchar",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS runtime_patch_level varchar",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS runtime_patched_at timestamptz",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS risk_facts jsonb",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS risk_assessed_at timestamptz",
    "ALTER TABLE turns ADD COLUMN IF NOT EXISTS queued_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE turns ADD COLUMN IF NOT EXISTS publish_attempt integer",
    "ALTER TABLE turns ADD COLUMN IF NOT EXISTS uploads jsonb NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS reasoning_tokens integer",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS duration_ms integer",
]


async def create_all() -> None:
    from .models import Base

    async with engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all never alters an existing table: columns added after a database
        # was first created are added here, idempotently.
        for ddl in ADDED_COLUMNS:
            await conn.execute(text(ddl))
