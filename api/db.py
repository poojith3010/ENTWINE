"""Shared async SQLAlchemy database engine and session dependency for FastAPI."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from typing import Final
from urllib.parse import quote_plus

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

PROJECT_ROOT: Final[str] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))


def _database_url() -> str:
    """Build an asyncpg SQLAlchemy URL from validated environment settings."""
    required = ("DB_USER", "DB_PASSWORD", "DB_NAME")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing database environment variables: {missing}")

    user = quote_plus(os.environ["DB_USER"])
    password = quote_plus(os.environ["DB_PASSWORD"])
    host = os.getenv("DB_HOST", "localhost")
    port = os.getenv("DB_PORT", "5432")
    database = quote_plus(os.environ["DB_NAME"])
    return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{database}"


DATABASE_URL: Final[str] = _database_url()
_ENGINE_KWARGS: dict[str, object] = {"pool_pre_ping": True}
if os.getenv("PYTEST_CURRENT_TEST"):
    _ENGINE_KWARGS["poolclass"] = NullPool
else:
    _ENGINE_KWARGS["pool_recycle"] = 1800

ENGINE: Final[AsyncEngine] = create_async_engine(DATABASE_URL, **_ENGINE_KWARGS)
SESSION_FACTORY: Final[async_sessionmaker[AsyncSession]] = async_sessionmaker(
    ENGINE,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield one SQLAlchemy async session and close it after the request."""
    async with SESSION_FACTORY() as session:
        yield session
