"""GET /stores/{store_id}/heatmap — per-zone visit frequency + avg dwell.

We emit two normalized scores in [0, 100]:
    visit_score  — distinct visitors / max(distinct visitors across zones)
    dwell_score  — avg dwell_ms     / max(avg dwell_ms across zones)

This makes the response directly consumable by the Streamlit overlay on
`Store 1 - layout.png` without further client-side math.
"""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1._common import day_bounds
from app.db.models import StoreEvent
from app.db.session import get_session

router = APIRouter(tags=["analytics"])


@router.get("/{store_id}/heatmap")
async def get_heatmap(
    store_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    on: date | None = Query(default=None),
) -> dict:
    start, end = day_bounds(on)

    rows = (
        await session.execute(
            select(
                StoreEvent.zone_id,
                func.count(distinct(StoreEvent.visitor_id)).label("visitors"),
                func.avg(StoreEvent.dwell_ms).label("avg_dwell_ms"),
            )
            .where(
                StoreEvent.store_id == store_id,
                StoreEvent.is_staff.is_(False),
                StoreEvent.zone_id.is_not(None),
                StoreEvent.timestamp >= start,
                StoreEvent.timestamp < end,
            )
            .group_by(StoreEvent.zone_id)
        )
    ).all()

    # data_confidence flag — spec: "Include data_confidence flag if fewer
    # than 20 sessions in window." We approximate a "session" as a distinct
    # visitor seen anywhere in the store today.
    total_sessions = int(
        (
            await session.execute(
                select(func.count(func.distinct(StoreEvent.visitor_id)))
                .where(
                    StoreEvent.store_id == store_id,
                    StoreEvent.is_staff.is_(False),
                    StoreEvent.timestamp >= start,
                    StoreEvent.timestamp < end,
                )
            )
        ).scalar_one()
        or 0
    )
    data_confidence = "high" if total_sessions >= 20 else "low"

    max_visitors = max((r.visitors for r in rows), default=0) or 1
    max_dwell = max((float(r.avg_dwell_ms or 0) for r in rows), default=0.0) or 1.0

    zones = [
        {
            "zone_id": r.zone_id,
            "visitors": int(r.visitors),
            "avg_dwell_ms": float(r.avg_dwell_ms) if r.avg_dwell_ms is not None else None,
            "visit_score": round(100.0 * r.visitors / max_visitors, 2),
            "dwell_score": round(
                100.0 * (float(r.avg_dwell_ms or 0)) / max_dwell, 2
            ) if r.avg_dwell_ms is not None else 0.0,
        }
        for r in rows
    ]
    # Hottest first — easier to consume in dashboards.
    zones.sort(key=lambda z: z["visit_score"], reverse=True)
    return {
        "store_id": store_id,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "data_confidence": data_confidence,
        "sessions_in_window": total_sessions,
        "zones": zones,
    }
