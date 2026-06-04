"""POST /events/ingest behaviour.

# PROMPT:
# "Write pytest tests for a FastAPI endpoint POST /events/ingest that
#  validates events with Pydantic, persists to Postgres with ON CONFLICT
#  DO NOTHING, supports partial success, and is idempotent. Cover: happy
#  path, replay (idempotency), intra-batch duplicate event_id, partial
#  success (mix of valid + invalid in same batch), empty list, batch
#  size cap."
#
# CHANGES MADE:
# - Replaced fake `db_session` fixture with a real Postgres dependency.
# - Asserted on header X-Trace-Id presence — the structured-logging
#   middleware should always set it.
"""
from __future__ import annotations

import uuid

import pytest


def _valid(event_id: str | None = None, **over) -> dict:
    base = {
        "event_id": event_id or str(uuid.uuid4()),
        "store_id": "TEST_S",
        "camera_id": "CAM_ENTRY_01",
        "visitor_id": "VIS_a",
        "event_type": "ENTRY",
        "timestamp": "2026-04-10T10:00:00Z",
    }
    base.update(over)
    return base


@pytest.mark.asyncio
async def test_ingest_happy_path(client, clean_store):
    eid1, eid2 = str(uuid.uuid4()), str(uuid.uuid4())
    r = await client.post("/events/ingest", json={"events": [
        _valid(event_id=eid1, store_id=clean_store),
        _valid(event_id=eid2, store_id=clean_store),
    ]})
    assert r.status_code == 200, r.text
    assert r.headers.get("x-trace-id")
    body = r.json()
    assert body == {"received": 2, "inserted": 2, "duplicates": 0,
                    "failed": 0, "errors": []}


@pytest.mark.asyncio
async def test_ingest_idempotent_replay(client, clean_store):
    eid = str(uuid.uuid4())
    payload = {"events": [_valid(event_id=eid, store_id=clean_store)]}
    r1 = await client.post("/events/ingest", json=payload)
    assert r1.json()["inserted"] == 1
    r2 = await client.post("/events/ingest", json=payload)
    assert r2.status_code == 200
    body = r2.json()
    assert body["inserted"] == 0
    assert body["duplicates"] == 1


@pytest.mark.asyncio
async def test_ingest_intra_batch_duplicate(client, clean_store):
    eid = str(uuid.uuid4())
    r = await client.post("/events/ingest", json={"events": [
        _valid(event_id=eid, store_id=clean_store),
        _valid(event_id=eid, store_id=clean_store,
               visitor_id="VIS_collision"),
    ]})
    body = r.json()
    assert body["received"] == 2
    assert body["inserted"] == 1
    assert body["duplicates"] == 1


@pytest.mark.asyncio
async def test_ingest_partial_success(client, clean_store):
    """Mix valid + malformed events in the same batch."""
    r = await client.post("/events/ingest", json={"events": [
        _valid(store_id=clean_store),
        {"bogus": True},  # missing all required fields
        _valid(store_id=clean_store, event_type="BILLING_QUEUE_JOIN"),  # no queue_depth
    ]})
    assert r.status_code == 200
    body = r.json()
    assert body["received"] == 3
    assert body["inserted"] == 1
    assert body["failed"] == 2
    indices = {e["index"] for e in body["errors"]}
    assert indices == {1, 2}


@pytest.mark.asyncio
async def test_ingest_empty_list_rejected(client):
    r = await client.post("/events/ingest", json={"events": []})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_ingest_batch_size_cap(client, clean_store):
    """501 events should be rejected with 413."""
    events = [_valid(store_id=clean_store) for _ in range(501)]
    r = await client.post("/events/ingest", json={"events": events})
    assert r.status_code == 413
