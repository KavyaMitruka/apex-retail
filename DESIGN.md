# DESIGN.md — Apex Retail Store Intelligence

This document explains the architecture of the Store Intelligence system, the
rationale behind the major design moves, and the points where an LLM
materially shaped the design (and where I overrode it).

## 1. North-Star Metric

Every component traces back to **offline store conversion rate** — *unique
visitors who completed a purchase ÷ total unique visitors in a session
window*. Detection improves the numerator's accuracy; the API surfaces
where conversion is leaking (funnel, heatmap, anomalies). Whenever a
trade-off arose, the test was: *does this make conversion rate more
accurate or more actionable?* If neither, the work was deferred.

## 2. System Topology

```
+--------------+        +--------------+        +--------------+
|  CCTV mp4    |  -->   | CV Pipeline  |  -->   |  FastAPI     |
|  (Store 1/2) |        | (workers)    |  POST  |  /ingest     |
+--------------+        +------+-------+        +------+-------+
                               | shared OSNet          |
                               | Re-ID gallery         v
                               | (BaseManager)   +-----+-----+
                               |                 | Postgres  |
                               |                 |  (events, |
                               |                 |   pos)    |
                               v                 +-----+-----+
                          batched, retried             |
                          HTTP (idempotent)            v
                                              +-------+--------+
                                              |  Streamlit UI  |
                                              |  (read-only)   |
                                              +----------------+
```

Three deployable units, one repo, one `pyproject.toml` with PEP-735 groups
(`api`, `pipeline`, `dashboard`) so each Docker image installs only the
deps it needs. Bound together by `docker compose up`.

## 3. Detection Pipeline

* **Process-per-camera** (`concurrent.futures.ProcessPoolExecutor`). I
  considered async-IO + threadpools but YOLO inference is GIL-heavy on
  CPU; only true processes give parallel throughput on macOS/Linux.
* **Frame batching** — buffer N=8 frames per YOLO forward pass. The cost
  of going from batch=1 → batch=8 is ~1.6× wall time, so per-frame cost
  drops ~5×.
* **ByteTrack** via `ultralytics.trackers.byte_tracker.BYTETracker` with a
  safe fallback to a hand-rolled greedy-IoU tracker if the import fails
  (Hungarian assignment via `lap`). This means the pipeline keeps
  producing events even if a dependency is wedged.
* **OSNet (osnet_x0_25) gallery** for cross-camera identity, lazily
  loaded inside each worker. The gallery is a single Python object
  shared through `multiprocessing.BaseManager`. A worker calls
  `match_or_register(embedding)` and receives back `(visitor_id, is_new)`
  — the **REENTRY** event branches off `is_new=False`.
* **Staff exclusion** uses a 50 µs HSV-uniform heuristic (torso slice →
  saturation/value mask → modal-hue distance from a configured per-store
  `uniform_hue_deg`). Three orders of magnitude cheaper than the VLM
  alternative (see CHOICES.md §1).

## 4. Event Schema & API

The wire schema is the spec verbatim: top-level identity fields with
`metadata.queue_depth`, `metadata.sku_zone`, `metadata.session_seq` etc.
Idempotency is anchored on `event_id` (UUIDv4 minted in the pipeline)
and enforced by Postgres `INSERT ... ON CONFLICT (event_id) DO NOTHING
RETURNING` — one statement per batch, race-free, and trivially
re-driveable. The batch limit of 500 is enforced at the Pydantic layer
so we fail fast at the API boundary.

POS correlation lives in a single helper (`app/api/v1/_common.py`) as a
correlated `EXISTS` subquery. Centralising it means `/metrics`,
`/funnel`, and `/anomalies` all use the *exact same* definition of a
"converted visitor". Five-minute window is a config knob
(`POS_CORRELATION_WINDOW_SEC`).

## 5. AI-Assisted Decisions

### 5.1  "Should staff classification use a VLM?"

**I prompted Claude with**: *"For excluding store staff from customer
metrics on retail CCTV, compare a uniform-colour HSV heuristic vs. a
Vision-Language Model call per detection. Account for ~50 person
detections/second across 4 cameras."*

**Claude proposed** GPT-4V on the first track-id sighting of each
visitor — argued accuracy was worth the latency. **I overrode** this:
a VLM call at 80 ms × 50 detections/s = 4 seconds of work per
real-time second, plus per-call cost. The HSV heuristic (~50 µs) covers
the "uniform top + visible badge" structure of Apex Retail staff at
under one ten-thousandth the compute. I kept the VLM idea documented
in CHOICES.md as a fallback for stores where the heuristic confidence
< 0.5 for ≥3 frames.

### 5.2  "How do we make `/events/ingest` partial-failure-friendly?"

**I asked Claude** how to keep the batch endpoint idempotent *and*
return per-event validation errors without blowing up the whole batch.
**Claude suggested** running each event through Pydantic
individually inside the route. I adapted that — but moved the
validation into a `_validate_one()` helper so we can return both a
`accepted_count` and a per-index `errors` array. The ORM insert still
happens as a single statement with `ON CONFLICT DO NOTHING`, so the
write path stays one round-trip while the *validation* path is per-row.

### 5.3  "Funnel sessionisation"

The spec says *"session is the unit, not raw events"* and *"re-entries
must not double-count"*. **I asked an LLM** for the simplest SQL pattern
that handles this. It suggested a window function gap-and-island over
`(visitor_id, timestamp)`. **I agreed** with the shape but simplified:
since REENTRY itself signals the gap, we group by `visitor_id` and use
`COUNT(DISTINCT visitor_id)` — adequate for the leaderboard view. The
window-function approach is documented as the migration path when we
need per-session breakdowns (queued for Phase 5).

## 6. Why Postgres (vs. SQLite / Timeseries DB)

Three reasons:

1. **Idempotent batched upsert** via `INSERT ... ON CONFLICT ... RETURNING`
   is a single-statement primitive in Postgres. SQLite has `INSERT OR
   IGNORE` but no `RETURNING` until 3.35; relying on it complicates the
   Docker base-image choice. With Postgres we get it for free.
2. **`JSONB` for `metadata`** with GIN-indexable keys (e.g.
   `metadata->>'queue_depth'`). Used in `/anomalies` queue-spike query.
3. **Operational realism** — Apex runs 40 stores. SQLite would force a
   per-store file or a write-through layer; Postgres ships ready for
   multi-store concurrency.

The downside is heavier Docker image and a managed service in
production; this is a defensible trade because the API is the read-heavy
analytics layer where the database semantics matter most.

## 7. Layout Deviation from Suggested Tree

The spec's suggested layout puts detection scripts at repo root and a
flat `app/` next to it. I used Python packages
(`pipeline/`, `app/`, `dashboard/`) because they share the
`pyproject.toml` and need clean import paths for the Docker images. The
content mapping is direct:

| Suggested file | Lives at |
|---|---|
| `detect.py` | `pipeline/detect.py` |
| `tracker.py` | `pipeline/tracker.py` |
| `emit.py`   | `pipeline/emitter.py` |
| `app/ingestion.py` | `app/api/v1/events.py` |
| `app/metrics.py`   | `app/api/v1/metrics.py` |
| ... | ... |

No semantics are lost.

## 8. What I'd Change With Another Week

* Replace the in-process Re-ID gallery with Redis + a `pgvector` index
  for sub-linear ANN lookups at 40-store scale.
* Move anomaly evaluation to a background `asyncio` task that writes to
  the `anomalies` table, so `GET /stores/{id}/anomalies` becomes a
  read-only join instead of a multi-CTE compute.
* Add a Faiss-shard for the OSNet gallery sharded by `store_id` so
  cross-store re-entry doesn't pollute identity.
