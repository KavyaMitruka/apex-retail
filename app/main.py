"""FastAPI app factory.

Phase 1 wires the bare app + /health so the container is immediately
healthcheck-green and downstream services (pipeline, dashboard) can boot.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.logging import install as install_logging
from app.db.base import Base
from app.db.session import engine
# Importing models registers them on Base.metadata for create_all.
from app.db import models  # noqa: F401


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Bootstrap tables on first boot. Safe to run repeatedly; Alembic takes
    # over once the schema starts evolving in production.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    # Graceful shutdown: ensures in-flight /events/ingest batches complete.
    await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Apex Retail — Store Intelligence API",
        version="0.1.0",
        lifespan=lifespan,
    )
    install_logging(app, level=settings.log_level)
    app.include_router(api_router)
    app.state.settings = settings
    return app


app = create_app()
