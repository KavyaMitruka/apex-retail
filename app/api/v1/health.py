"""GET /health — liveness + per-store STALE_FEED warning.

Per spec: "Service status, last event timestamp **per store**,
STALE_FEED warning if >10 min lag." We also gracefully degrade to a
DB-unavailable 503 response.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import StoreEvent
from app.db.session import get_session

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    threshold = settings.stale_feed_threshold_sec

    try:
        rows = (
            await session.execute(
                select(StoreEvent.store_id, func.max(StoreEvent.timestamp))
                .group_by(StoreEvent.store_id)
            )
        ).all()
    except SQLAlchemyError as exc:
        # Spec — Part C: graceful degradation with structured body, no stack trace.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "degraded", "error": "database_unavailable",
                    "type": exc.__class__.__name__},
        ) from exc

    stores: dict[str, dict] = {}
    any_stale = False
    global_last: datetime | None = None
    for store_id, last_ts in rows:
        lag = (now - last_ts).total_seconds() if last_ts else None
        stale = bool(lag is not None and lag > threshold)
        any_stale = any_stale or stale
        if last_ts and (global_last is None or last_ts > global_last):
            global_last = last_ts
        stores[store_id] = {
            "last_event_ts": last_ts.isoformat() if last_ts else None,
            "lag_seconds": lag,
            "stale_feed": stale,
        }

    return {
        "status": "ok",
        "now": now.isoformat(),
        "last_event_ts": global_last.isoformat() if global_last else None,
        "any_stale_feed": any_stale,
        "stale_feed_threshold_sec": threshold,
        "stores": stores,
    }
