"""GET /stores/{store_id}/metrics — today's headline KPIs.

Returns:
    unique_visitors        — distinct visitor_ids (excluding is_staff=true)
    converted_visitors     — visitors who hit BILLING within POS window
    conversion_rate        — converted / unique (0..1, null if 0 visitors)
    avg_dwell_ms           — mean ZONE_DWELL.dwell_ms across all zones
    current_queue_depth    — last reported queue_depth from BILLING_QUEUE_JOIN
    abandonment_rate       — ABANDON / (JOIN) for today

All KPIs respect the store_id filter and the "today" UTC window (override
via ?date=YYYY-MM-DD for the historical sample dataset).
"""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1._common import (
    converted_visitors_subquery,
    day_bounds,
    unique_visitors_query,
)
from app.db.models import StoreEvent
from app.db.session import get_session

router = APIRouter(tags=["analytics"])


@router.get("/{store_id}/metrics")
async def get_metrics(
    store_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    on: date | None = Query(default=None, description="Override 'today' (UTC)."),
) -> dict:
    start, end = day_bounds(on)

    # 1) Unique non-staff visitors today.
    unique = (await session.execute(unique_visitors_query(store_id, start, end))).scalar_one()

    # 2) Converted visitors via POS 5-min correlation.
    conv_rows = (
        await session.execute(converted_visitors_subquery(store_id, start, end))
    ).scalars().all()
    converted = len(conv_rows)

    # 3) Average dwell across ZONE_DWELL events.
    avg_dwell = (
        await session.execute(
            select(func.avg(StoreEvent.dwell_ms)).where(
                StoreEvent.store_id == store_id,
                StoreEvent.event_type == "ZONE_DWELL",
                StoreEvent.is_staff.is_(False),
                StoreEvent.timestamp >= start,
                StoreEvent.timestamp < end,
            )
        )
    ).scalar()

    # 4) Current queue depth = queue_depth from the most recent JOIN event.
    last_queue = (
        await session.execute(
            select(StoreEvent.event_metadata["queue_depth"].as_integer())
            .where(
                StoreEvent.store_id == store_id,
                StoreEvent.event_type == "BILLING_QUEUE_JOIN",
            )
            .order_by(StoreEvent.timestamp.desc())
            .limit(1)
        )
    ).scalar()

    # 5) Abandonment rate. Computed in a single pass with conditional aggregates.
    join_abandon = (
        await session.execute(
            select(
                func.sum(case((StoreEvent.event_type == "BILLING_QUEUE_JOIN", 1), else_=0)),
                func.sum(case((StoreEvent.event_type == "BILLING_QUEUE_ABANDON", 1), else_=0)),
            ).where(
                StoreEvent.store_id == store_id,
                StoreEvent.is_staff.is_(False),
                StoreEvent.timestamp >= start,
                StoreEvent.timestamp < end,
            )
        )
    ).one()
    joins, abandons = (join_abandon[0] or 0), (join_abandon[1] or 0)
    abandonment_rate = (abandons / joins) if joins else None

    return {
        "store_id": store_id,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "unique_visitors": int(unique or 0),
        "converted_visitors": converted,
        "conversion_rate": (converted / unique) if unique else None,
        "avg_dwell_ms": float(avg_dwell) if avg_dwell is not None else None,
        "current_queue_depth": int(last_queue) if last_queue is not None else None,
        "billing_joins": int(joins),
        "billing_abandons": int(abandons),
        "abandonment_rate": abandonment_rate,
    }
