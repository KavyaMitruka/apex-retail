#!/usr/bin/env bash
# =============================================================================
# Apex Retail — one-command run of the detection pipeline against the clips.
#
# Spec requirements addressed:
#   - "README explains how to run the detection pipeline against the clips"
#   - "where the output goes"  -> POST /events/ingest on the API
#   - Acceptance gate: GET /stores/STORE_BLR_002/metrics must return JSON.
#
# Usage:
#   ./run.sh                       # batch mode, all cameras, store=STORE_BLR_002
#   ./run.sh --realtime            # paced to video FPS (live-dashboard bonus)
#   ./run.sh --max-frames 200      # smoke test
#   ./run.sh --stores "Store 1"    # process only Store 1 folder
#
# Env overrides:
#   API_BASE_URL   default http://127.0.0.1:8000
#   STORE_ID       default STORE_BLR_002
# =============================================================================
set -euo pipefail

API="${API_BASE_URL:-http://127.0.0.1:8000}"
STORE="${STORE_ID:-STORE_BLR_002}"

echo "==> Apex Retail pipeline"
echo "    api    = $API"
echo "    store  = $STORE"

# Wait for the API.
for i in {1..20}; do
  if curl -fs "$API/health" > /dev/null 2>&1; then break; fi
  echo "  waiting for API ($i/20)..."
  sleep 1.5
done

# Load POS rows under the same store_id so conversion correlation works.
echo "==> Loading POS CSV with target_store_id=$STORE"
curl -fsS -X POST "$API/admin/load-pos?target_store_id=$STORE" || true
echo

# Process all clips. Default to a moderate stride so a laptop can finish in
# minutes; override with --stride 1 for full-fidelity replay.
echo "==> Running CV pipeline"
uv run python -m pipeline.main \
  --api "$API" \
  --store-id "$STORE" \
  --workers 4 \
  --stride 5 \
  --no-reid \
  "$@"

echo
echo "==> Done. Check the API:"
echo "    curl $API/stores/$STORE/metrics?on=2026-04-10"
echo "    curl $API/stores/$STORE/funnel?on=2026-04-10"
echo "    curl $API/stores/$STORE/heatmap?on=2026-04-10"
echo "    curl $API/stores/$STORE/anomalies?on=2026-04-10"
