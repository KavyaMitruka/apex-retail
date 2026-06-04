# syntax=docker/dockerfile:1.7
# =============================================================================
# CV pipeline image — YOLOv8 + ByteTrack + OSNet Re-ID.
# Default base: python:slim (CPU). For GPU, change base to
#   nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04 and install Python 3.11
#   then point uv at it via UV_PYTHON. This image still uses `uv` for deps.
# =============================================================================

ARG PYTHON_VERSION=3.11
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.5.8 /uv /uvx /usr/local/bin/

# OpenCV + ffmpeg runtime libs needed by ultralytics for mp4 decoding.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
COPY pyproject.toml uv.lock* README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev --group pipeline \
    || uv sync --no-install-project --no-dev --group pipeline

COPY pipeline ./pipeline
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --group pipeline

# ---------- runtime ----------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY --from=builder /app/.venv     /app/.venv
COPY --from=builder /app/pipeline  /app/pipeline

# Entry point launches the multiprocessing orchestrator. Each child process
# pins to one camera mp4; frames are batched (frame-batching) before YOLO
# inference for throughput.
CMD ["python", "-m", "pipeline.main"]
