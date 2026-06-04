"""Structured request logging + global error handler.

Per Part C of the spec, every request must log:
    trace_id, store_id, endpoint, latency_ms, event_count, status_code

We do this with a Starlette middleware that:
  1. Mints a `trace_id` (UUID4) and attaches it to the request state and
     the response header `X-Trace-Id`.
  2. Tries to extract `store_id` from the URL path (the analytics
     endpoints follow `/stores/{store_id}/...`).
  3. Times the request and emits one structured JSON log line on
     completion or failure.

Global exception handlers convert unexpected errors into a sanitized
JSON 500 — no stack traces leak to clients (spec: "No raw stack traces
in responses").
"""
from __future__ import annotations

import json
import re
import sys
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware

_STORE_PATH_RE = re.compile(r"/stores/([^/]+)")


def _setup_loguru(level: str) -> None:
    """Configure Loguru to emit single-line JSON to stdout."""

    def _sink(message) -> None:  # type: ignore[no-untyped-def]
        record = message.record
        payload: dict[str, Any] = {
            "ts": record["time"].isoformat(),
            "level": record["level"].name,
            "msg": record["message"],
            **{k: v for k, v in record["extra"].items()},
        }
        # Print raw JSON so log aggregators can parse cleanly.
        sys.stdout.write(json.dumps(payload, default=str) + "\n")
        sys.stdout.flush()

    logger.remove()
    logger.add(_sink, level=level)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Emit one structured log line per HTTP request."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        trace_id = request.headers.get("X-Trace-Id") or uuid.uuid4().hex
        request.state.trace_id = trace_id

        path = request.url.path
        m = _STORE_PATH_RE.search(path)
        store_id = m.group(1) if m else None

        # If this is /events/ingest, peek at the Content-Length as a cheap
        # event_count estimator (parsing the body would double-read it).
        event_count = None
        if path.endswith("/events/ingest"):
            event_count = request.headers.get("X-Event-Count")
            if event_count is not None:
                try:
                    event_count = int(event_count)
                except ValueError:
                    event_count = None

        t0 = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Trace-Id"] = trace_id
            return response
        finally:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.bind(
                trace_id=trace_id,
                store_id=store_id,
                method=request.method,
                endpoint=path,
                latency_ms=latency_ms,
                event_count=event_count,
                status_code=status_code,
            ).info("http_request")


def install(app: FastAPI, level: str = "INFO") -> None:
    """Wire middleware + global exception handlers + JSON loguru sink."""
    _setup_loguru(level)
    app.add_middleware(RequestLoggingMiddleware)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", None)
        logger.bind(
            trace_id=trace_id,
            endpoint=request.url.path,
            exc_type=exc.__class__.__name__,
        ).exception("unhandled_exception")
        # NEVER leak the stack trace or exc message verbatim.
        return JSONResponse(
            status_code=500,
            content={
                "error": "internal_server_error",
                "trace_id": trace_id,
            },
        )
