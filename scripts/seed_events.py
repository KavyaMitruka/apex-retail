"""Seed synthetic events for analytics testing.

Generates a realistic day's worth of events for store ST1008 on 2026-04-10
(the date present in the POS CSV) so /metrics, /funnel, /heatmap, /anomalies
have data to chew on.

Visitor cohorts:
    - 40 visitors hit ENTRY + at least one ZONE
    - 25 of those also hit BILLING_QUEUE_JOIN
    - 15 of those convert (BILLING zone event within 5 min before a POS tx
      — the POS CSV has its earliest transactions at 12:15:05)
    - 5 abandon the queue
    - 2 staff members generate noise events that must be filtered out
"""
from __future__ import annotations

import json
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx

import os
API = os.getenv("API_BASE_URL", "http://127.0.0.1:8000")
STORE = "ST1008"
DAY = datetime(2026, 4, 10, tzinfo=timezone.utc)
ZONES = ["SKINCARE", "MAKEUP", "FRAGRANCE", "HAIRCARE"]
SKU_MAP = {
    "SKINCARE": "MOISTURISER",
    "MAKEUP": "LIPSTICK",
    "FRAGRANCE": "PERFUME",
    "HAIRCARE": "SHAMPOO",
}

random.seed(42)


def ev(**kw) -> dict:
    base = {"event_id": str(uuid.uuid4()), "store_id": STORE, "is_staff": False,
            "confidence": round(random.uniform(0.7, 0.99), 2)}
    base.update(kw)
    # Pydantic schema requires Z-suffixed ISO strings.
    base["timestamp"] = base["timestamp"].astimezone(timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )
    return base


def build() -> list[dict]:
    events: list[dict] = []

    # POS txs in the CSV begin at 12:15:05. To count as conversions we need
    # BILLING-zone events within [tx - 5min, tx]. Use 12:11 for converters.
    pos_first = DAY.replace(hour=12, minute=15, second=5)

    for i in range(40):
        vid = f"VIS_{i:03d}"
        # ENTRY between 10:00 and 13:00
        entry_ts = DAY.replace(hour=10) + timedelta(minutes=random.randint(0, 180))
        events.append(ev(
            visitor_id=vid, camera_id="CAM_ENTRY_01", event_type="ENTRY",
            timestamp=entry_ts,
        ))

        # 1-3 zone dwells
        for s in range(1, random.randint(2, 4)):
            zone = random.choice(ZONES)
            dwell_ts = entry_ts + timedelta(minutes=2 * s)
            events.append(ev(
                visitor_id=vid, camera_id="CAM_ZONE_01", event_type="ZONE_DWELL",
                timestamp=dwell_ts, zone_id=zone, sku_zone=SKU_MAP[zone],
                dwell_ms=random.randint(3000, 25000), session_seq=s,
            ))

        # 25 join the billing queue
        if i < 25:
            qd = random.randint(1, 5)
            # 5 of these (i = 15..19) cause a queue spike
            if 15 <= i < 20:
                qd = random.randint(8, 12)
            join_ts = pos_first - timedelta(minutes=random.randint(1, 4))
            events.append(ev(
                visitor_id=vid, camera_id="CAM_BILLING_01",
                event_type="BILLING_QUEUE_JOIN", timestamp=join_ts,
                zone_id="BILLING", metadata={"queue_depth": qd},
            ))

            # First 15 convert: emit a BILLING zone dwell just before a POS tx.
            if i < 15:
                events.append(ev(
                    visitor_id=vid, camera_id="CAM_BILLING_01",
                    event_type="ZONE_DWELL", timestamp=join_ts + timedelta(seconds=30),
                    zone_id="BILLING", dwell_ms=45000, session_seq=99,
                ))
            # 5 abandon (i = 20..24)
            elif i >= 20:
                events.append(ev(
                    visitor_id=vid, camera_id="CAM_BILLING_01",
                    event_type="BILLING_QUEUE_ABANDON",
                    timestamp=join_ts + timedelta(minutes=2),
                    zone_id="BILLING", metadata={"queue_depth": qd},
                ))

    # Staff noise — must be filtered out of all metrics.
    for s in range(2):
        sid = f"STAFF_{s}"
        for k in range(5):
            events.append(ev(
                visitor_id=sid, camera_id="CAM_ZONE_01", event_type="ZONE_DWELL",
                timestamp=DAY.replace(hour=11) + timedelta(minutes=10 * k),
                zone_id="BILLING", dwell_ms=60000, is_staff=True, session_seq=k,
            ))

    return events


def main() -> int:
    events = build()
    print(f"generated {len(events)} events", file=sys.stderr)
    inserted_total = 0
    with httpx.Client(timeout=30.0) as c:
        # Chunk into batches of 500 to respect the API contract.
        for i in range(0, len(events), 500):
            batch = events[i : i + 500]
            r = c.post(f"{API}/events/ingest", json={"events": batch})
            r.raise_for_status()
            body = r.json()
            inserted_total += body["inserted"]
            print(json.dumps(body), file=sys.stderr)
    print(f"total inserted: {inserted_total}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
