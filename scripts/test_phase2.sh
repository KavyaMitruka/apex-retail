#!/usr/bin/env bash
# Quick functional test for Phase 2 endpoints. Requires API on :8000.
set -euo pipefail
BASE=${BASE:-http://127.0.0.1:8000}

p() { python3 -m json.tool; }

echo "=== /health (empty) ==="
curl -s "$BASE/health" | p

echo; echo "=== ingest batch (3 events) ==="
curl -s -X POST "$BASE/events/ingest" -H "Content-Type: application/json" -d '{
  "events": [
    {"event_id":"11111111-1111-4111-8111-111111111111","store_id":"STORE_BLR_002","camera_id":"CAM_ENTRY_01","visitor_id":"VIS_a","event_type":"ENTRY","timestamp":"2026-03-03T14:22:10Z","is_staff":false,"confidence":0.92},
    {"event_id":"22222222-2222-4222-8222-222222222222","store_id":"STORE_BLR_002","camera_id":"CAM_ZONE_01","visitor_id":"VIS_a","event_type":"ZONE_DWELL","timestamp":"2026-03-03T14:23:05Z","zone_id":"SKINCARE","sku_zone":"MOISTURISER","dwell_ms":8400,"is_staff":false,"confidence":0.91,"session_seq":5},
    {"event_id":"33333333-3333-4333-8333-333333333333","store_id":"STORE_BLR_002","camera_id":"CAM_BILLING_01","visitor_id":"VIS_a","event_type":"BILLING_QUEUE_JOIN","timestamp":"2026-03-03T14:30:00Z","zone_id":"BILLING","is_staff":false,"metadata":{"queue_depth":4}}
  ]}' | p

echo; echo "=== replay (expect 3 duplicates, 0 inserted) ==="
curl -s -X POST "$BASE/events/ingest" -H "Content-Type: application/json" -d '{
  "events": [
    {"event_id":"11111111-1111-4111-8111-111111111111","store_id":"STORE_BLR_002","camera_id":"CAM_ENTRY_01","visitor_id":"VIS_a","event_type":"ENTRY","timestamp":"2026-03-03T14:22:10Z"},
    {"event_id":"22222222-2222-4222-8222-222222222222","store_id":"STORE_BLR_002","camera_id":"CAM_ZONE_01","visitor_id":"VIS_a","event_type":"ZONE_DWELL","timestamp":"2026-03-03T14:23:05Z","zone_id":"SKINCARE","dwell_ms":8400},
    {"event_id":"33333333-3333-4333-8333-333333333333","store_id":"STORE_BLR_002","camera_id":"CAM_BILLING_01","visitor_id":"VIS_a","event_type":"BILLING_QUEUE_JOIN","timestamp":"2026-03-03T14:30:00Z","zone_id":"BILLING","metadata":{"queue_depth":4}}
  ]}' | p

echo; echo "=== validation: queue event missing queue_depth (expect 422) ==="
curl -s -X POST "$BASE/events/ingest" -H "Content-Type: application/json" -d '{
  "events":[{"event_id":"44444444-4444-4444-8444-444444444444","store_id":"S","camera_id":"C","visitor_id":"V","event_type":"BILLING_QUEUE_JOIN","timestamp":"2026-03-03T14:30:00Z"}]
}' | p

echo; echo "=== validation: naive timestamp (expect 422) ==="
curl -s -X POST "$BASE/events/ingest" -H "Content-Type: application/json" -d '{
  "events":[{"event_id":"55555555-5555-4555-8555-555555555555","store_id":"S","camera_id":"C","visitor_id":"V","event_type":"ENTRY","timestamp":"2026-03-03T14:30:00"}]
}' | p

echo; echo "=== /health after ingest ==="
curl -s "$BASE/health" | p

echo; echo "=== load POS CSV ==="
curl -s -X POST "$BASE/admin/load-pos" | p
