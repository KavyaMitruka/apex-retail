"""SQLAlchemy 2.0 models for the Store Intelligence event store.

Design notes
------------
* `store_events.event_id` is the **idempotency key**. A UNIQUE constraint
  combined with `INSERT ... ON CONFLICT DO NOTHING` gives exactly-once
  effect for at-least-once delivery from the CV pipeline.
* Time-series queries (today's metrics, 5-min POS correlation) are indexed
  on `(store_id, timestamp)` — the common WHERE clause.
* `event_type` is a check-constrained string instead of a Postgres ENUM so
  that adding a new event type (e.g. `PURCHASE_EXIT`) does not require an
  `ALTER TYPE` migration.
* `event_metadata` is JSONB for free-form fields like `queue_depth`.
  The Python attribute is renamed because `metadata` is reserved on the
  Declarative `Base`.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

# ---------------------------------------------------------------------------
# Allowed event_type values. Centralised so schemas + DB stay in sync.
# ---------------------------------------------------------------------------
EVENT_TYPES: tuple[str, ...] = (
    "ENTRY",
    "REENTRY",                  # Edge case: visitor returns after leaving
    "EXIT",
    "ZONE_DWELL",
    "ZONE_ENTER",
    "ZONE_EXIT",
    "BILLING_QUEUE_JOIN",       # Edge case: queue depth tracking
    "BILLING_QUEUE_ABANDON",    # Edge case: abandonment metric
    "BILLING_QUEUE_LEAVE",
    "PURCHASE",
)

ANOMALY_SEVERITIES: tuple[str, ...] = ("INFO", "WARN", "CRITICAL")


class StoreEvent(Base):
    """One row per detection event emitted by the CV pipeline."""

    __tablename__ = "store_events"

    # event_id is client-generated UUIDv4 — that's what makes ingest idempotent.
    event_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True)

    store_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    camera_id: Mapped[str] = mapped_column(String(64), nullable=False)
    visitor_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    zone_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sku_zone: Mapped[str | None] = mapped_column(String(64), nullable=True)

    dwell_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_staff: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("false")
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    session_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Renamed because `metadata` is reserved by SQLAlchemy's DeclarativeBase.
    event_metadata: Mapped[dict[str, Any] | None] = mapped_column(
        "metadata", JSONB, nullable=True
    )

    # When the row was persisted (audit / lag computation).
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('"
            + "','".join(EVENT_TYPES)
            + "')",
            name="ck_store_events_event_type",
        ),
        # Composite index powers /metrics, /funnel, /heatmap WHERE clauses.
        Index("ix_events_store_ts", "store_id", "timestamp"),
        # Visitor timeline lookups (Re-ID continuity checks in /funnel).
        Index("ix_events_visitor_ts", "visitor_id", "timestamp"),
        # Billing-zone queries for POS correlation.
        Index(
            "ix_events_store_zone_ts",
            "store_id",
            "zone_id",
            "timestamp",
        ),
    )


class PosTransaction(Base):
    """Point-of-sale transactions used for conversion correlation."""

    __tablename__ = "pos_transactions"

    # Composite PK because the source CSV has one row per *line item*
    # (multiple product_ids per order). For conversion we collapse on
    # (store_id, transaction_id) — but we keep all rows for basket analytics.
    order_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(Integer, primary_key=True)

    store_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    brand_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    total_amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)

    __table_args__ = (
        Index("ix_pos_store_ts", "store_id", "timestamp"),
    )


class Anomaly(Base):
    """Detected anomalies (queue spike, conversion drop, dead zone).

    Written by the analytics endpoints / a scheduled job in Phase 3+.
    """

    __tablename__ = "anomalies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
        index=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "severity IN ('"
            + "','".join(ANOMALY_SEVERITIES)
            + "')",
            name="ck_anomalies_severity",
        ),
    )
