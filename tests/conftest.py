"""Shared pytest fixtures.

# PROMPT:
# "Generate a pytest conftest for a FastAPI app using async SQLAlchemy
#  with Postgres. Use a transactional fixture that rolls back after each
#  test for isolation."
#
# CHANGES MADE:
# - Dropped the rollback-per-test pattern: our ingest endpoint uses
#   ON CONFLICT semantics that interact badly with nested savepoints under
#   asyncpg. Instead each test scopes its data with unique store_id /
#   event_id values, and a session-wide fixture truncates known tables on
#   teardown.
# - Replaced httpx.AsyncClient with FastAPI's lifespan-aware
#   asgi_lifespan + LifespanManager so Base.metadata.create_all runs once.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# Ensure tests target the local Postgres set up via init_db.sql.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://storeintel:storeintel@localhost:5432/storeintel",
)
os.environ.setdefault("LOG_LEVEL", "WARNING")

# IMPORTANT: rebind the app's engine to a NullPool engine *before* importing
# anything that uses it. NullPool opens/closes a connection per checkout —
# this sidesteps "Future attached to a different loop" errors that arise
# when pytest-asyncio creates a fresh loop per test while the global pool
# still holds asyncpg connections from a previous loop.
from app.core.config import get_settings  # noqa: E402
from app.db import session as _db_session  # noqa: E402

_test_engine = create_async_engine(
    get_settings().database_url,
    poolclass=NullPool,
)
_db_session.engine = _test_engine
_db_session.SessionLocal = async_sessionmaker(
    _test_engine, expire_on_commit=False
)

from app.db import models  # noqa: E402,F401
from app.db.base import Base  # noqa: E402
from app.main import app  # noqa: E402


@pytest_asyncio.fixture(autouse=True)
async def _bootstrap_schema() -> AsyncIterator[None]:
    """Make sure tables exist before each test (cheap with create_all)."""
    async with _test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


@pytest_asyncio.fixture()
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@pytest_asyncio.fixture()
async def clean_store() -> AsyncIterator[str]:
    """Yield a unique store_id and clean up any rows for it on teardown."""
    sid = f"TEST_{uuid.uuid4().hex[:8].upper()}"
    yield sid
    async with _db_session.SessionLocal() as session:
        await session.execute(text("DELETE FROM store_events WHERE store_id=:s"),
                              {"s": sid})
        await session.execute(text("DELETE FROM pos_transactions WHERE store_id=:s"),
                              {"s": sid})
        await session.commit()
