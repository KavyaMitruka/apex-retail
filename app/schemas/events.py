"""Pydantic v2 schemas for the event ingest contract.

The contract mirrors the spec exactly:

    {
      "event_id": "uuid-v4",
      "store_id": "STORE_BLR_002",
      "camera_id": "CAM_ENTRY_01",
      "visitor_id": "VIS_c8a2f1",
      "event_type": "ZONE_DWELL",
      "timestamp": "2026-03-03T14:22:10Z",
      "zone_id": "SKINCARE",
      "dwell_ms": 8400,
      "is_staff": false,
      "confidence": 0.91,
      "metadata": {"queue_depth": null},
      "sku_zone": "MOISTURISER",
      "session_seq": 5
    }

Edge cases enforced here (fail fast at the API boundary):
* Batch size capped at 500 (see settings.ingest_max_batch).
* `event_type` must be one of the allowed values (mirrors the DB CHECK).
* `dwell_ms`, `confidence`, `session_seq` must be non-negative.
* `timestamp` is normalised to UTC-aware datetime; naïve datetimes are
  rejected so we never silently mis-bucket the 5-min POS window.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.db.models import EVENT_TYPES

EventType = Literal[
    "ENTRY",
    "REENTRY",
    "EXIT",
    "ZONE_DWELL",
    "ZONE_ENTER",
    "ZONE_EXIT",
    "BILLING_QUEUE_JOIN",
    "BILLING_QUEUE_ABANDON",
    "BILLING_QUEUE_LEAVE",
    "PURCHASE",
]
# Sanity check: the Literal above must stay in lockstep with the DB tuple.
assert set(EventType.__args__) == set(EVENT_TYPES), \
    "EventType Literal drifted from db.models.EVENT_TYPES"


_INSTANTANEOUS_TYPES = {"ENTRY", "EXIT", "REENTRY", "ZONE_ENTER", "ZONE_EXIT"}


class EventIn(BaseModel):
    """One detection event as emitted by the CV pipeline.

    Per the spec (PDF page 5), `metadata` is the container for
    `queue_depth`, `sku_zone`, and `session_seq`. For backwards-compat
    with the original prompt text, we also accept these at the top level
    and *fold them in* during validation so downstream code only sees
    the canonical nested form.
    """

    model_config = ConfigDict(
        extra="ignore",          # tolerate the legacy top-level sku_zone/session_seq
        str_strip_whitespace=True,
        populate_by_name=True,
    )

    event_id: UUID
    store_id: str = Field(min_length=1, max_length=64)
    camera_id: str = Field(min_length=1, max_length=64)
    visitor_id: str = Field(min_length=1, max_length=64)
    event_type: EventType
    timestamp: datetime
    zone_id: str | None = Field(default=None, max_length=64)
    dwell_ms: int = Field(default=0, ge=0,
                          description="Duration in ms; 0 for instantaneous events.")
    is_staff: bool = False
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Legacy top-level shadows (folded into metadata in the validator).
    sku_zone: str | None = Field(default=None, exclude=True, max_length=64)
    session_seq: int | None = Field(default=None, exclude=True, ge=0)

    @field_validator("timestamp")
    @classmethod
    def _require_tz(cls, v: datetime) -> datetime:
        # Reject naïve datetimes — the POS correlation window depends on it.
        if v.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware (use ...Z or +00:00)")
        return v.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _normalise_and_check(self) -> "EventIn":
        # Fold legacy top-level keys into metadata so all readers see one shape.
        md = dict(self.metadata or {})
        if self.sku_zone is not None and "sku_zone" not in md:
            md["sku_zone"] = self.sku_zone
        if self.session_seq is not None and "session_seq" not in md:
            md["session_seq"] = self.session_seq
        self.metadata = md

        # Spec: dwell_ms must be 0 for instantaneous events.
        if self.event_type in _INSTANTANEOUS_TYPES and self.dwell_ms != 0:
            # Don't reject — clamp. Producers may emit a tiny non-zero by mistake.
            self.dwell_ms = 0

        # ZONE_DWELL must carry zone_id + dwell_ms > 0.
        if self.event_type == "ZONE_DWELL":
            if not self.zone_id:
                raise ValueError("ZONE_DWELL requires zone_id")
            if self.dwell_ms <= 0:
                raise ValueError("ZONE_DWELL requires dwell_ms > 0")

        # Queue events: queue_depth required (non-negative int).
        if self.event_type in {"BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON"}:
            qd = md.get("queue_depth")
            if qd is None or not isinstance(qd, int) or qd < 0:
                raise ValueError(
                    "billing queue events require metadata.queue_depth (non-negative int)"
                )
        return self


class EventBatchIn(BaseModel):
    """A batch of events. Capped by the API for memory + write predictability."""

    model_config = ConfigDict(extra="forbid")

    events: list[EventIn] = Field(min_length=1, max_length=500)


class IngestResponse(BaseModel):
    received: int
    inserted: int                              # actually persisted
    duplicates: int                            # rejected by idempotency key
    failed: int = 0                            # validation failures (per-event)
    errors: list[dict[str, Any]] = []          # [{index:int, errors:[{field,type,msg}]}]
