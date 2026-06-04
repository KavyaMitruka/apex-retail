"""Schema validation tests.

# PROMPT:
# "Write pytest tests for a Pydantic v2 event schema. Cover the happy
#  path AND these edge cases: naive timestamp rejection, ZONE_DWELL
#  semantic check (zone_id + dwell_ms required), BILLING_QUEUE_JOIN
#  requires metadata.queue_depth, instantaneous events get dwell_ms=0,
#  legacy top-level sku_zone/session_seq are folded into metadata."
#
# CHANGES MADE:
# - Added confidence-bounds test (0..1) which the prompt missed.
# - Removed `extra='forbid'` test because we relaxed to 'ignore' so legacy
#   top-level keys are tolerated and folded.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.events import EventIn


def _evt(**over) -> dict:
    base = {
        "event_id": str(uuid.uuid4()),
        "store_id": "S",
        "camera_id": "C",
        "visitor_id": "V",
        "event_type": "ENTRY",
        "timestamp": "2026-04-10T10:00:00Z",
    }
    base.update(over)
    return base


def test_entry_event_minimal_ok():
    ev = EventIn.model_validate(_evt())
    assert ev.dwell_ms == 0
    assert ev.metadata == {}


def test_naive_timestamp_rejected():
    with pytest.raises(ValidationError) as ei:
        EventIn.model_validate(_evt(timestamp="2026-04-10T10:00:00"))
    assert any("timezone-aware" in e["msg"] for e in ei.value.errors())


def test_zone_dwell_requires_zone_and_dwell():
    # Missing zone_id
    with pytest.raises(ValidationError):
        EventIn.model_validate(_evt(event_type="ZONE_DWELL", dwell_ms=1000))
    # dwell_ms == 0 is rejected
    with pytest.raises(ValidationError):
        EventIn.model_validate(_evt(event_type="ZONE_DWELL", zone_id="SKINCARE"))


def test_zone_dwell_ok():
    ev = EventIn.model_validate(_evt(
        event_type="ZONE_DWELL", zone_id="SKINCARE", dwell_ms=8400,
    ))
    assert ev.zone_id == "SKINCARE"
    assert ev.dwell_ms == 8400


def test_billing_queue_join_requires_queue_depth():
    with pytest.raises(ValidationError) as ei:
        EventIn.model_validate(_evt(event_type="BILLING_QUEUE_JOIN"))
    assert any("queue_depth" in e["msg"] for e in ei.value.errors())

    ev = EventIn.model_validate(
        _evt(event_type="BILLING_QUEUE_JOIN", metadata={"queue_depth": 3})
    )
    assert ev.metadata["queue_depth"] == 3


def test_instantaneous_dwell_clamped_to_zero():
    """ENTRY/EXIT/REENTRY have dwell_ms=0 per spec; non-zero is clamped."""
    ev = EventIn.model_validate(_evt(event_type="ENTRY", dwell_ms=99))
    assert ev.dwell_ms == 0


def test_legacy_sku_zone_session_seq_folded_into_metadata():
    """Tolerate the old flat shape — fold into metadata."""
    ev = EventIn.model_validate(_evt(
        event_type="ZONE_DWELL", zone_id="SKINCARE", dwell_ms=1000,
        sku_zone="MOISTURISER", session_seq=5,
    ))
    assert ev.metadata.get("sku_zone") == "MOISTURISER"
    assert ev.metadata.get("session_seq") == 5


def test_confidence_bounds():
    EventIn.model_validate(_evt(confidence=0.0))
    EventIn.model_validate(_evt(confidence=1.0))
    with pytest.raises(ValidationError):
        EventIn.model_validate(_evt(confidence=1.5))
    with pytest.raises(ValidationError):
        EventIn.model_validate(_evt(confidence=-0.1))


def test_unknown_event_type_rejected():
    with pytest.raises(ValidationError):
        EventIn.model_validate(_evt(event_type="LOITER"))


def test_timestamp_normalised_to_utc():
    ev = EventIn.model_validate(_evt(timestamp="2026-04-10T15:30:00+05:30"))
    assert ev.timestamp.tzinfo == timezone.utc
    assert ev.timestamp.hour == 10  # 15:30+05:30 -> 10:00 UTC
