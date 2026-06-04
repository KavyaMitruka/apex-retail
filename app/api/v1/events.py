"""POST /events/ingest — idempotent batch ingest with partial success.

Per the spec (PDF Part B): the endpoint must accept batches of up to 500
events, be idempotent by `event_id`, support **partial success on
malformed events**, and return a **structured error response**.

Design
------
* The request body is intentionally lenient at the *list* boundary: we
  accept a JSON object with `events: list[Any]` and validate each event
  individually. Malformed events return per-index errors; valid events
  are still persisted.
* Persistence uses `INSERT ... ON CONFLICT (event_id) DO NOTHING
  RETURNING event_id` — race-free idempotency in a single statement.
* Intra-batch duplicate `event_id`s are collapsed in Python before the
  INSERT (Postgres ON CONFLICT only fires against already-committed
  rows, not against rows in the same statement).
* HTTP status code: 200 if anything was accepted, 422 if every event
  failed validation, 500/503 only for true server faults.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import StoreEvent
from app.db.session import get_session
from app.schemas.events import EventIn, IngestResponse

router = APIRouter(tags=["events"])


def _error_dict(ve: ValidationError) -> list[dict[str, Any]]:
    """Convert a Pydantic ValidationError into the per-event error contract."""
    return [
        {
            "field": ".".join(str(p) for p in e["loc"]),
            "type": e["type"],
            "msg": e["msg"],
        }
        for e in ve.errors()
    ]


@router.post(
    "/ingest",
    response_model=IngestResponse,
    status_code=status.HTTP_200_OK,
    summary="Idempotently ingest a batch of detection events",
)
async def ingest_events(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    body: dict[str, Any] = Body(..., embed=False),
) -> IngestResponse:
    settings = get_settings()
    raw_events = body.get("events")
    if not isinstance(raw_events, list) or len(raw_events) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="body must contain non-empty 'events' list",
        )
    received = len(raw_events)
    if received > settings.ingest_max_batch:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"batch exceeds max of {settings.ingest_max_batch} events",
        )

    # ---- Per-event validation (partial success) ----------------------
    valid: list[EventIn] = []
    errors: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_events):
        try:
            valid.append(EventIn.model_validate(raw))
        except ValidationError as ve:
            errors.append({"index": idx, "errors": _error_dict(ve)})
        except Exception as exc:  # noqa: BLE001
            errors.append({
                "index": idx,
                "errors": [{"field": "", "type": "server_error", "msg": str(exc)}],
            })

    payload: IngestResponse
    if not valid:
        # Whole batch is malformed — still 422 (no work was done).
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"received": received, "inserted": 0, "errors": errors},
        )
    # ---- Build INSERT values from validated events -------------------
    rows = [
        {
            "event_id": str(ev.event_id),
            "store_id": ev.store_id,
            "camera_id": ev.camera_id,
            "visitor_id": ev.visitor_id,
            "event_type": ev.event_type,
            "timestamp": ev.timestamp,
            "zone_id": ev.zone_id,
            "sku_zone": ev.metadata.get("sku_zone"),
            "dwell_ms": ev.dwell_ms,
            "is_staff": ev.is_staff,
            "confidence": ev.confidence,
            "session_seq": ev.metadata.get("session_seq"),
            "event_metadata": ev.metadata,
        }
        for ev in valid
    ]

    # Deduplicate *within* the batch first — `ON CONFLICT` can only fire
    # against rows already committed, not against rows being inserted in
    # the same statement (which would raise CardinalityViolation otherwise).
    seen: set[str] = set()
    deduped: list[dict] = []
    for r in rows:
        if r["event_id"] in seen:
            continue
        seen.add(r["event_id"])
        deduped.append(r)

    intra_batch_dupes = received - len(deduped)

    stmt = (
        pg_insert(StoreEvent)
        .values(deduped)
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(StoreEvent.event_id)
    )

    try:
        result = await session.execute(stmt)
        inserted_ids = result.scalars().all()
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        # Database-level failure — escalate to 503 (graceful degradation).
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "database_unavailable",
                    "type": exc.__class__.__name__},
        ) from exc

    inserted = len(inserted_ids)
    # duplicates = (intra-batch dupes) + (existing-row conflicts)
    duplicates = (received - len(errors)) - inserted
    return IngestResponse(
        received=received,
        inserted=inserted,
        duplicates=max(0, duplicates),
        failed=len(errors),
        errors=errors,
    )
