"""Shared helpers for analytics endpoints.

Two things live here:

1. `day_bounds()` — returns (start_utc, end_utc) for "today". Apex stores
   span multiple Indian cities but all timestamps are persisted in UTC,
   so we keep this simple and accept a `?date=YYYY-MM-DD` override for
   replay against historical data (the sample dataset is from March 2026).

2. `converted_visitors_subquery()` — the canonical POS 5-min correlation
   join used by /metrics and /funnel. A visitor seen in the BILLING zone
   within `POS_CORRELATION_WINDOW_SEC` seconds *before* a POS transaction
   for the same store counts as converted.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import Select, and_, distinct, func, select

from app.core.config import get_settings
from app.db.models import PosTransaction, StoreEvent


def day_bounds(d: date | None = None) -> tuple[datetime, datetime]:
    """Return [start, end) UTC datetimes for the given date (default today)."""
    target = d or datetime.now(timezone.utc).date()
    start = datetime.combine(target, time.min, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def converted_visitors_subquery(store_id: str, start: datetime, end: datetime) -> Select:
    """Distinct visitor_ids that converted (visited BILLING within 5 min before a POS tx).

    Implementation note: we use a correlated EXISTS rather than a JOIN so
    each visitor is counted at most once even if they triggered multiple POS
    rows (line items in the same order). Index `ix_pos_store_ts` makes the
    inner lookup an index range scan.
    """
    settings = get_settings()
    window = timedelta(seconds=settings.pos_correlation_window_sec)

    pos_match = (
        select(PosTransaction.order_id)
        .where(
            PosTransaction.store_id == store_id,
            PosTransaction.timestamp.between(StoreEvent.timestamp, StoreEvent.timestamp + window),
        )
        .limit(1)
        .correlate(StoreEvent)
        .scalar_subquery()
    )

    return (
        select(distinct(StoreEvent.visitor_id).label("visitor_id"))
        .where(
            StoreEvent.store_id == store_id,
            StoreEvent.zone_id == "BILLING",
            StoreEvent.is_staff.is_(False),
            StoreEvent.timestamp >= start,
            StoreEvent.timestamp < end,
            pos_match.is_not(None),
        )
    )


def unique_visitors_query(store_id: str, start: datetime, end: datetime) -> Select:
    """Count distinct non-staff visitors in the window."""
    return (
        select(func.count(distinct(StoreEvent.visitor_id)))
        .where(
            StoreEvent.store_id == store_id,
            StoreEvent.is_staff.is_(False),
            StoreEvent.timestamp >= start,
            StoreEvent.timestamp < end,
        )
    )
