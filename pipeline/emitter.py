"""Batched, retry-safe event emitter for /events/ingest.

Buffers events up to `batch_size` (max 500 per API contract) and POSTs
asynchronously. A background flusher also fires every `flush_interval_sec`
so the tail of the video doesn't sit in the buffer forever.

Retry policy: 3 attempts with exponential backoff. Because /events/ingest
is idempotent, retrying after a transient error is always safe.
"""
from __future__ import annotations

import threading
import time
from queue import Empty, Queue
from typing import Any

import httpx
from loguru import logger


class EventEmitter:
    def __init__(
        self,
        api_base_url: str,
        batch_size: int = 500,
        flush_interval_sec: float = 2.0,
        max_retries: int = 3,
    ) -> None:
        self.url = f"{api_base_url.rstrip('/')}/events/ingest"
        self.batch_size = min(batch_size, 500)
        self.flush_interval = flush_interval_sec
        self.max_retries = max_retries

        self._q: Queue[dict[str, Any]] = Queue()
        self._stop = threading.Event()
        self._client = httpx.Client(timeout=10.0)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

        self.stats = {"sent": 0, "inserted": 0, "duplicates": 0, "failed": 0}

    # -- public API --------------------------------------------------------
    def emit(self, event: dict[str, Any]) -> None:
        self._q.put(event)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._client.close()

    # -- internals ---------------------------------------------------------
    def _loop(self) -> None:
        buf: list[dict[str, Any]] = []
        last_flush = time.monotonic()
        while not self._stop.is_set() or not self._q.empty() or buf:
            try:
                ev = self._q.get(timeout=0.2)
                buf.append(ev)
            except Empty:
                pass
            now = time.monotonic()
            full = len(buf) >= self.batch_size
            stale = buf and (now - last_flush) >= self.flush_interval
            if full or (self._stop.is_set() and buf) or stale:
                self._send(buf)
                buf.clear()
                last_flush = now

    def _send(self, batch: list[dict[str, Any]]) -> None:
        payload = {"events": batch}
        delay = 0.5
        for attempt in range(1, self.max_retries + 1):
            try:
                r = self._client.post(self.url, json=payload)
                r.raise_for_status()
                body = r.json()
                self.stats["sent"] += body["received"]
                self.stats["inserted"] += body["inserted"]
                self.stats["duplicates"] += body["duplicates"]
                logger.debug(
                    "emitter: batch={} inserted={} duplicates={}",
                    body["received"], body["inserted"], body["duplicates"],
                )
                return
            except httpx.HTTPError as exc:
                logger.warning(
                    "emitter attempt {}/{} failed: {}",
                    attempt, self.max_retries, exc,
                )
                time.sleep(delay)
                delay *= 2
        self.stats["failed"] += len(batch)
        logger.error("emitter: gave up after {} attempts ({} events dropped)",
                     self.max_retries, len(batch))
