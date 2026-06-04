# syntax=docker/dockerfile:1.7
# =============================================================================
# FastAPI image — built with uv for sub-second dependency installs.
# Two-stage build:
#   1) builder: uv sync into /app/.venv (cached layer keyed by uv.lock)
#   2) runtime: copy venv + source, run uvicorn
# =============================================================================

ARG PYTHON_VERSION=3.11

# ---------- builder ----------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

# Pull the `uv` static binary from the official distroless image — the
# Astral-recommended pattern; avoids `pip install uv` cold-start cost.
COPY --from=ghcr.io/astral-sh/uv:0.5.8 /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Copy only lock + manifest first to maximise Docker layer cache hits.
COPY pyproject.toml uv.lock* README.md ./
# `--frozen` will fail if uv.lock is missing — first build generates it.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev --group api \
    || uv sync --no-install-project --no-dev --group api

# Now copy source and install the project itself (editable=false).
COPY app ./app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --group api

# ---------- runtime ----------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/app   /app/app

EXPOSE 8000
# Edge case: graceful shutdown so in-flight /events/ingest batches finish.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
