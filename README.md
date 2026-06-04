# Apex Retail — Store Intelligence API

## Problem Statement

Retail stores struggle to understand customer behavior because they lack data on how shoppers move through the store. Traditional point-of-sale (POS) systems only capture transactions, not the customer journey. Questions like "How many people entered the store?", "Which zones get the most foot traffic?", "How long do customers wait in the billing queue?", and "What is our conversion rate?" remain unanswered.

This project solves that problem by turning raw CCTV footage into structured, actionable analytics. It automatically detects people, tracks them across cameras, identifies which store zones they visit, measures dwell times, and correlates this behavioral data with POS transactions to compute conversion funnels.

## What This Solution Does

This end-to-end system processes in-store CCTV video feeds and produces:

- **Unique visitor counts** per store per day
- **Conversion funnels** (entry → zone visit → billing queue → purchase)
- **Dwell heatmaps** showing which zones get the most traffic and time
- **Queue anomaly detection** (sudden spikes in billing queue depth, dead zones with no visitors)
- **Real-time health monitoring** with per-store feed freshness alerts

The system emits structured events for every customer action:
- `ENTRY` / `REENTRY` — when a person enters the store
- `ZONE_ENTER` / `ZONE_DWELL` / `ZONE_EXIT` — zone visit tracking
- `BILLING_QUEUE_JOIN` / `BILLING_QUEUE_ABANDON` — queue behavior
- `EXIT` — when a person leaves the store

These events are stored in PostgreSQL and exposed via a REST API for analytics dashboards.

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                     CCTV Video Clips                              │
│  (entry cameras, zone cameras, billing area cameras)             │
└──────────────────────────────┬──────────────────────────────────┘
                               │
                               v
┌─────────────────────────────────────────────────────────────────┐
│                  Detection Pipeline (multiprocessing)            │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐          │
│  │  Camera 1    │  │  Camera 2    │  │  Camera N    │          │
│  │  Worker      │  │  Worker      │  │  Worker      │          │
│  │              │  │              │  │              │          │
│  │  YOLOv8      │  │  YOLOv8      │  │  YOLOv8      │          │
│  │  ByteTrack   │  │  ByteTrack   │  │  ByteTrack   │          │
│  │  OSNet Re-ID │  │  OSNet Re-ID │  │  OSNet Re-ID │          │
│  │  Zone Hit    │  │  Zone Hit    │  │  Zone Hit    │          │
│  │  Event Emit  │  │  Event Emit  │  │  Event Emit  │          │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘          │
│         │                  │                  │                  │
│         └──────────────────┴──────────────────┘                  │
│                            │                                     │
│                            v                                     │
│                   Batched HTTP POST                             │
│                   /events/ingest                                 │
└────────────────────────────┬───────────────────────────────────┘
                             │
                             v
┌─────────────────────────────────────────────────────────────────┐
│                      FastAPI Backend                            │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐          │
│  │   Events     │  │   Analytics  │  │   Health     │          │
│  │   Ingest     │  │   Endpoints  │  │   Monitoring │          │
│  │              │  │              │  │              │          │
│  │  Idempotent  │  │  /metrics    │  │  /health     │          │
│  │  Partial     │  │  /funnel     │  │  Per-store   │          │
│  │  Success     │  │  /heatmap    │  │  STALE_FEED  │          │
│  │              │  │  /anomalies  │  │              │          │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘          │
│         │                  │                  │                  │
└─────────┼──────────────────┼──────────────────┼──────────────────┘
          │                  │                  │
          v                  v                  v
┌─────────────────────────────────────────────────────────────────┐
│                      PostgreSQL 16                              │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐                              │
│  │ store_events │  │   pos        │                              │
│  │  (behaviors) │  │  (transactions)│                             │
│  └──────────────┘  └──────────────┘                              │
└─────────────────────────────────────────────────────────────────┘
                             │
                             v
┌─────────────────────────────────────────────────────────────────┐
│                    Streamlit Dashboard                           │
│              (read-only visualization of analytics)               │
└─────────────────────────────────────────────────────────────────┘
```

## Tech Stack

| Layer        | Technology                                                      |
|--------------|-----------------------------------------------------------------|
| Project mgmt | [`uv`](https://github.com/astral-sh/uv) (PEP 735 dependency groups) |
| CV pipeline  | YOLOv8 (object detection) · ByteTrack (tracking) · OSNet Re-ID (cross-camera identity) |
| Backend      | FastAPI · SQLAlchemy 2.0 (async) · Pydantic v2 · PostgreSQL 16 |
| Concurrency  | `multiprocessing.ProcessPoolExecutor` (one worker per camera) + frame batching |
| Dashboard    | Streamlit + Plotly                                              |
| Runtime      | Docker Compose (single `docker compose up`)                     |

## Quick Start

### With Docker (recommended)

```bash
# 1. Copy environment file
cp .env.example .env

# 2. Install dependencies
uv lock

# 3. Start all services (API, Postgres, Dashboard)
docker compose up --build

# 4. In a new terminal, run the detection pipeline
./run.sh

# 5. Open the dashboard
open http://localhost:8501
```

### Without Docker (using local Postgres)

If you have Postgres running locally:

```bash
# 1. Set database URL
export DATABASE_URL="postgresql+asyncpg://<user>:<password>@localhost:5432/storeintel"

# 2. Start the API
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# 3. In a new terminal, start the dashboard
uv run streamlit run dashboard/streamlit_app.py --server.port 8501

# 4. In a new terminal, initialize the database
psql -U <user> -d storeintel -f scripts/init_db.sql

# 5. Run the detection pipeline
./run.sh
```

## Running the Detection Pipeline

> **Note:** The `Store 1/` and `Store 2/` video folders are not included in this repository (they are too large for Git). To run the detection pipeline, you must first upload your video clips into folders named `Store 1/` and `Store 2/` in the project root, then run the pipeline.

`run.sh` is the one-shot entrypoint that processes video clips and emits events to the API:

1. Waits for the API to be healthy
2. Loads POS transaction data with `target_store_id=STORE_BLR_002` (configurable)
3. Spawns one process per camera for parallel processing
4. Each worker: decodes video → runs YOLOv8 detection → ByteTrack tracking → OSNet Re-ID → zone hit-testing → event emission
5. POSTs batched events to `/events/ingest` (idempotent by `event_id`)

```bash
./run.sh                            # Full run, all cameras, store=STORE_BLR_002
./run.sh --max-frames 200           # Smoke test (processes only 200 frames per camera)
./run.sh --realtime                 # Paced to video FPS (for live simulation)
./run.sh --store-id STORE_BLR_001   # Use a different store ID
./run.sh --stride 4                 # Process every Nth frame (default: 8)
./run.sh --stores "Store 1"         # Process only Store 1 folder
./run.sh --stores "Store 2"         # Process only Store 2 folder
```

## API Endpoints

Once the API is running, you can access:

| Endpoint | Description |
|----------|-------------|
| `GET http://localhost:8000/docs` | Interactive OpenAPI / Swagger UI |
| `GET http://localhost:8000/health` | System health with per-store feed freshness warnings |
| `POST http://localhost:8000/events/ingest` | Ingest customer events (idempotent, partial success) |
| `GET http://localhost:8000/stores/{id}/metrics?on=YYYY-MM-DD` | KPIs: unique visitors, conversion rate, avg dwell, queue depth |
| `GET http://localhost:8000/stores/{id}/funnel?on=YYYY-MM-DD` | Conversion funnel by stage |
| `GET http://localhost:8000/stores/{id}/heatmap?on=YYYY-MM-DD` | Zone visit counts with dwell times and data confidence |
| `GET http://localhost:8000/stores/{id}/anomalies?on=YYYY-MM-DD` | Detected anomalies with suggested actions |
| `POST http://localhost:8000/admin/load-pos?target_store_id=` | Load POS transactions from CSV |

## Key Features

### Event Schema

All events follow a structured schema with:
- `event_id`: UUIDv4 for idempotency
- `store_id`: Store identifier
- `camera_id`: Which camera captured the event
- `timestamp`: When the event occurred
- `event_type`: One of ENTRY, REENTRY, EXIT, ZONE_ENTER, ZONE_DWELL, ZONE_EXIT, BILLING_QUEUE_JOIN, BILLING_QUEUE_ABANDON
- `metadata`: Nested object with `sku_zone`, `session_seq`, `dwell_ms`

### Staff Exclusion

The pipeline automatically excludes staff members using an HSV color heuristic — staff typically wear uniforms with consistent colors, which are filtered out before event emission.

### Cross-Camera Re-Identification

OSNet embeddings allow the system to recognize the same person across different cameras, enabling accurate REENTRY events and preventing double-counting of unique visitors.

### Zone Configuration

Store zones are defined as polygons in `pipeline/config/zones.yaml` keyed by camera ID. The system supports multiple stores with different zone layouts.

### Real-Time Mode

With `--realtime`, the pipeline paces processing to match the video's frame rate, enabling live simulation of real-time event ingestion.

## Testing

```bash
uv run pytest --cov=app -q
```

The test suite covers:
- Event schema validation
- Ingest endpoint idempotency and partial success
- Analytics endpoints edge cases (empty stores, staff exclusion, zero purchases)
- 23 tests total

## Edge Cases Handled

| Case | How It's Handled |
|------|------------------|
| Group entry (2–4 people) | Counted per `track_id`, not detection blobs |
| Staff exclusion | HSV uniform-color heuristic in `pipeline/utils/staff_heuristic.py` |
| Re-entry / Re-ID | OSNet gallery enables cross-camera identity matching |
| Queue buildup | `BILLING_QUEUE_JOIN` / `BILLING_QUEUE_ABANDON` events track queue behavior |
| POS correlation | 5-minute window joins transactions with visitor events |
| Partial ingest failure | Returns detailed error response with success/failure counts |
| Database downtime | Graceful 503 response with no stack traces |

## Project Structure

```
.
├── app/                    # FastAPI backend
│   ├── api/v1/            # API endpoints
│   ├── core/              # Configuration, logging
│   ├── db/                # SQLAlchemy models, session
│   └── schemas/           # Pydantic schemas
├── dashboard/             # Streamlit dashboard
├── pipeline/              # CV detection pipeline
│   ├── config/            # Zone polygons, settings
│   └── utils/             # Staff heuristic, helpers
├── scripts/               # Database initialization, seeding
├── tests/                 # Pytest suite
├── docker/                # Dockerfiles for each service
├── DESIGN.md              # Architecture and design decisions
├── CHOICES.md             # AI-assisted decision rationale
├── run.sh                 # Pipeline entrypoint
└── docker-compose.yml     # Service orchestration
```
