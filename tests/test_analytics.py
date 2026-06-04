"""Analytics endpoints + edge cases.

# PROMPT:
# "Write pytest tests for /stores/{id}/metrics, /funnel, /heatmap,
#  /anomalies. Cover edge cases: empty store, all-staff clip, zero
#  purchases, re-entry-not-double-counted in funnel, queue spike
#  produces a CRITICAL anomaly."
#
# CHANGES MADE:
# - The re-entry test asserts on funnel STAGE counts, not just anomaly
#   counts — the spec specifically calls out "re-entries must not
#   double-count a visitor".
# - Added staff_exclusion test that mixes is_staff=true and false in
#   the same store to make sure aggregates filter cleanly.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest


DATE = "2026-04-10"
DAY = datetime(2026, 4, 10, 10, 0, 0, tzinfo=timezone.utc)


def _ev(store_id, **over):
    base = {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM",
        "visitor_id": "V0",
        "event_type": "ENTRY",
        "timestamp": DAY.isoformat().replace("+00:00", "Z"),
    }
    base.update(over)
    return base


async def _ingest(client, events):
    r = await client.post("/events/ingest", json={"events": events})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_empty_store_metrics(client, clean_store):
    r = await client.get(f"/stores/{clean_store}/metrics", params={"on": DATE})
    assert r.status_code == 200
    body = r.json()
    assert body["unique_visitors"] == 0
    assert body["conversion_rate"] is None
    assert body["abandonment_rate"] is None


@pytest.mark.asyncio
async def test_staff_excluded_from_metrics(client, clean_store):
    """Mix one customer + one staff member; staff must not count."""
    await _ingest(client, [
        _ev(clean_store, visitor_id="VIS_customer", is_staff=False),
        _ev(clean_store, visitor_id="STAFF_a", is_staff=True),
    ])
    r = await client.get(f"/stores/{clean_store}/metrics", params={"on": DATE})
    assert r.json()["unique_visitors"] == 1


@pytest.mark.asyncio
async def test_zero_purchases_handled(client, clean_store):
    """Store with visitors but zero POS rows → conversion_rate == 0."""
    await _ingest(client, [
        _ev(clean_store, visitor_id="V1"),
        _ev(clean_store, visitor_id="V2"),
    ])
    body = (await client.get(f"/stores/{clean_store}/metrics",
                             params={"on": DATE})).json()
    assert body["unique_visitors"] == 2
    assert body["conversion_rate"] == 0.0


@pytest.mark.asyncio
async def test_funnel_does_not_double_count_reentry(client, clean_store):
    """Spec: re-entries must not double-count a visitor in the funnel."""
    t0 = DAY.isoformat().replace("+00:00", "Z")
    t1 = (DAY + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    t2 = (DAY + timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    await _ingest(client, [
        _ev(clean_store, visitor_id="V1", event_type="ENTRY", timestamp=t0),
        _ev(clean_store, visitor_id="V1", event_type="REENTRY", timestamp=t1),
        _ev(clean_store, visitor_id="V1", event_type="ZONE_DWELL",
            zone_id="SKINCARE", dwell_ms=5000, timestamp=t2),
    ])
    body = (await client.get(f"/stores/{clean_store}/funnel",
                             params={"on": DATE})).json()
    stages = {s["stage"]: s["visitors"] for s in body["stages"]}
    # ENTRY counts distinct visitor_ids only, so V1 -> 1 (not 2).
    assert stages["ENTRY"] == 1
    assert stages["ZONE_VISIT"] == 1


@pytest.mark.asyncio
async def test_heatmap_data_confidence_low_when_few_sessions(
    client, clean_store
):
    await _ingest(client, [
        _ev(clean_store, visitor_id="V1", event_type="ZONE_DWELL",
            zone_id="SKINCARE", dwell_ms=5000),
    ])
    body = (await client.get(f"/stores/{clean_store}/heatmap",
                             params={"on": DATE})).json()
    assert body["data_confidence"] == "low"
    assert body["sessions_in_window"] == 1


@pytest.mark.asyncio
async def test_queue_spike_anomaly_critical(client, clean_store):
    t = DAY.isoformat().replace("+00:00", "Z")
    await _ingest(client, [
        _ev(clean_store, visitor_id="V1", event_type="BILLING_QUEUE_JOIN",
            zone_id="BILLING", timestamp=t, metadata={"queue_depth": 12}),
    ])
    body = (await client.get(f"/stores/{clean_store}/anomalies",
                             params={"on": DATE})).json()
    spikes = [a for a in body["active"] if a["kind"] == "QUEUE_SPIKE"]
    assert len(spikes) == 1
    assert spikes[0]["severity"] == "CRITICAL"
    assert "suggested_action" in spikes[0]


@pytest.mark.asyncio
async def test_health_per_store_lag(client, clean_store):
    await _ingest(client, [_ev(clean_store, visitor_id="V1")])
    body = (await client.get("/health")).json()
    assert clean_store in body["stores"]
    assert body["stores"][clean_store]["last_event_ts"]
    # The seeded event is months old → must be stale.
    assert body["stores"][clean_store]["stale_feed"] is True
