"""GET /stores/{store_id}/anomalies — live anomaly detection.

Three classes detected on-demand, each with a `severity` (INFO/WARN/CRITICAL)
and a `suggested_action` string per the spec (PDF Part B).

Heuristics
----------
* **QUEUE_SPIKE** — max queue_depth in window. severity ≥10 → CRITICAL,
                    ≥6 → WARN, else INFO.
* **CONVERSION_DROP** — today's conversion_rate < 0.5 × 7-day baseline,
                        with ≥30 visitors today (avoid noise on slow days).
* **DEAD_ZONE** — known zone with **no visits in the last 30 minutes** of
                  the window (spec: "no visits in 30 min").
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1._common import (
    converted_visitors_subquery,
    day_bounds,
    unique_visitors_query,
)
from app.db.models import StoreEvent
from app.db.session import get_session

router = APIRouter(tags=["analytics"])

QUEUE_LOOKBACK_MIN = 15
QUEUE_WARN = 6
QUEUE_CRITICAL = 10
CONV_DROP_RATIO = 0.5
CONV_MIN_VISITORS = 30
DEAD_ZONE_MIN_STORE_VISITORS = 50


def _severity(depth: int) -> str:
    if depth >= QUEUE_CRITICAL:
        return "CRITICAL"
    if depth >= QUEUE_WARN:
        return "WARN"
    return "INFO"


@router.get("/{store_id}/anomalies")
async def get_anomalies(
    store_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    on: date | None = Query(default=None),
) -> dict:
    start, end = day_bounds(on)
    out: list[dict] = []

    # ------------------------------------------------------------------ Queue
    # Scan the entire requested window for the max queue_depth, returning both
    # the value and the timestamp at which it occurred. This works for both
    # real-time ("today") and historical (`?on=` replay) calls.
    qrow = (
        await session.execute(
            select(
                StoreEvent.timestamp,
                StoreEvent.event_metadata["queue_depth"].as_integer().label("qd"),
            )
            .where(
                StoreEvent.store_id == store_id,
                StoreEvent.event_type == "BILLING_QUEUE_JOIN",
                StoreEvent.timestamp >= start,
                StoreEvent.timestamp < end,
            )
            .order_by(StoreEvent.event_metadata["queue_depth"].as_integer().desc())
            .limit(1)
        )
    ).one_or_none()
    if qrow is not None and qrow.qd is not None and qrow.qd >= QUEUE_WARN:
        sev = _severity(int(qrow.qd))
        out.append({
            "kind": "QUEUE_SPIKE",
            "severity": sev,
            "message": f"Queue depth reached {int(qrow.qd)} at {qrow.timestamp.isoformat()}",
            "suggested_action": (
                "Open additional billing counter immediately" if sev == "CRITICAL"
                else "Notify floor manager; consider opening another counter"
            ),
            "details": {
                "max_queue_depth": int(qrow.qd),
                "occurred_at": qrow.timestamp.isoformat(),
                "warn_threshold": QUEUE_WARN,
                "critical_threshold": QUEUE_CRITICAL,
            },
        })

    # ----------------------------------------------------------- Conversion
    today_unique = int(
        (await session.execute(unique_visitors_query(store_id, start, end))).scalar_one() or 0
    )
    if today_unique >= CONV_MIN_VISITORS:
        today_conv = len((await session.execute(
            converted_visitors_subquery(store_id, start, end))).scalars().all())
        today_rate = today_conv / today_unique

        # 7-day rolling baseline (excluding today).
        base_start = start - timedelta(days=7)
        base_unique = int(
            (await session.execute(
                unique_visitors_query(store_id, base_start, start))).scalar_one() or 0
        )
        base_conv = len((await session.execute(
            converted_visitors_subquery(store_id, base_start, start))).scalars().all())
        base_rate = (base_conv / base_unique) if base_unique else None

        if base_rate and today_rate < CONV_DROP_RATIO * base_rate:
            sev = "CRITICAL" if today_rate < 0.25 * base_rate else "WARN"
            out.append({
                "kind": "CONVERSION_DROP",
                "severity": sev,
                "message": (
                    f"Conversion {today_rate:.1%} is below 50% of 7-day baseline "
                    f"{base_rate:.1%}"
                ),
                "suggested_action": (
                    "Page operations lead; audit POS feed, queue, and staffing"
                    if sev == "CRITICAL"
                    else "Investigate funnel drop-off; check billing area for friction"
                ),
                "details": {
                    "today_conversion_rate": today_rate,
                    "baseline_7d_rate": base_rate,
                },
            })

    # --------------------------------------------------------------- Dead zones
    # Spec: "no visits in 30 min". For each known zone (any zone seen in
    # the last 7 days for this store), check whether it has a visit in the
    # last 30 minutes of the requested window.
    DEAD_ZONE_LOOKBACK_MIN = 30
    dead_lookback_start = end - timedelta(minutes=DEAD_ZONE_LOOKBACK_MIN)

    if today_unique >= DEAD_ZONE_MIN_STORE_VISITORS:
        recent_zones = {
            z for (z,) in (await session.execute(
                select(distinct(StoreEvent.zone_id))
                .where(
                    StoreEvent.store_id == store_id,
                    StoreEvent.zone_id.is_not(None),
                    StoreEvent.is_staff.is_(False),
                    StoreEvent.timestamp >= dead_lookback_start,
                    StoreEvent.timestamp < end,
                )
            )).all() if z
        }
        known_zones = {
            z for (z,) in (await session.execute(
                select(distinct(StoreEvent.zone_id))
                .where(
                    StoreEvent.store_id == store_id,
                    StoreEvent.zone_id.is_not(None),
                    StoreEvent.timestamp >= start - timedelta(days=7),
                    StoreEvent.timestamp < end,
                )
            )).all() if z
        }
        for dead in sorted(known_zones - recent_zones):
            out.append({
                "kind": "DEAD_ZONE",
                "severity": "WARN",
                "message": f"Zone {dead} has had no visits in the last "
                           f"{DEAD_ZONE_LOOKBACK_MIN} min",
                "suggested_action": (
                    "Send associate to verify zone is accessible and merchandised"
                ),
                "details": {
                    "zone_id": dead,
                    "lookback_min": DEAD_ZONE_LOOKBACK_MIN,
                },
            })

    return {
        "store_id": store_id,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "active": out,
        "count": len(out),
    }
