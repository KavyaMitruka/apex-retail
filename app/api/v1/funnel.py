"""GET /stores/{store_id}/funnel — conversion funnel with drop-off %.

Stages (each is a distinct-visitor count):
    1. ENTRY               — visitor entered the store
    2. ZONE_VISIT          — visited any product zone (ZONE_DWELL or ZONE_ENTER)
    3. BILLING_QUEUE       — joined the billing queue
    4. PURCHASE            — POS-correlated conversion (5-min window)

Each visitor is counted once per stage (set semantics) so the funnel is
strictly monotonic decreasing. Drop-off % is computed against the previous
stage; the first stage has drop_off=null.
"""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1._common import converted_visitors_subquery, day_bounds
from app.db.models import StoreEvent
from app.db.session import get_session

router = APIRouter(tags=["analytics"])


async def _distinct_visitors(session, store_id, start, end, where_extra) -> int:
    stmt = (
        select(func.count(distinct(StoreEvent.visitor_id)))
        .where(
            StoreEvent.store_id == store_id,
            StoreEvent.is_staff.is_(False),
            StoreEvent.timestamp >= start,
            StoreEvent.timestamp < end,
        )
        .where(where_extra)
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


@router.get("/{store_id}/funnel")
async def get_funnel(
    store_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    on: date | None = Query(default=None),
) -> dict:
    start, end = day_bounds(on)

    entry = await _distinct_visitors(
        session, store_id, start, end, StoreEvent.event_type == "ENTRY"
    )
    zone_visit = await _distinct_visitors(
        session, store_id, start, end,
        or_(StoreEvent.event_type == "ZONE_DWELL", StoreEvent.event_type == "ZONE_ENTER"),
    )
    billing = await _distinct_visitors(
        session, store_id, start, end,
        StoreEvent.event_type == "BILLING_QUEUE_JOIN",
    )
    purchase = len(
        (await session.execute(converted_visitors_subquery(store_id, start, end)))
        .scalars().all()
    )

    stages = [
        ("ENTRY", entry),
        ("ZONE_VISIT", zone_visit),
        ("BILLING_QUEUE", billing),
        ("PURCHASE", purchase),
    ]

    out = []
    prev: int | None = None
    for name, count in stages:
        # Drop-off vs previous stage. Clamped at 0 to defend against
        # late-arriving ENTRY events that lag behind ZONE_DWELL (the
        # pipeline is best-effort ordered, not strictly ordered).
        drop = None
        if prev is not None and prev > 0:
            drop = max(0.0, 1.0 - (count / prev))
        out.append({"stage": name, "visitors": count, "drop_off": drop})
        prev = count

    return {
        "store_id": store_id,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "stages": out,
    }
