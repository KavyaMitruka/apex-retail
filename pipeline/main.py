"""Pipeline orchestrator — discovers cameras, spawns workers, shares Re-ID gallery.

Concurrency model
-----------------
We use ``concurrent.futures.ProcessPoolExecutor`` so each camera runs in
its own OS process. CPU-bound numerics (torch, opencv) bypass the GIL,
giving real parallelism on multi-core machines.

The Re-ID gallery is a single in-memory object that workers reach via a
``multiprocessing.Manager`` proxy. This is intentionally simple — for
sustained production load a Redis ANN index (faiss-redis) would be the
swap-in. The gallery interface (``match_or_register``) is identical.

Camera role discovery
---------------------
Filenames in the supplied dataset already encode the role:

    "CAM 3 - entry.mp4"      → role=entry
    "CAM 1 - zone.mp4"       → role=zone
    "CAM 5 - billing.mp4"    → role=billing
    "entry 1.mp4"            → role=entry
    "billing_area.mp4"       → role=billing

A camera_id is derived deterministically from the path so re-runs are idempotent
(ingest dedups on event_id anyway, but this keeps logs stable).

Smoke-test invocation
---------------------
    uv run python -m pipeline.main --max-frames 200 --stride 5 \
        --stores "Store 1" --api http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing.managers import BaseManager
from pathlib import Path

import httpx
from loguru import logger

from pipeline.reid_gallery import ReIDGallery
from pipeline.worker import CameraSpec, WorkerConfig, run_worker

# --- Re-ID gallery manager (one shared gallery across all workers) --------
class _GalleryManager(BaseManager):
    pass


_GalleryManager.register(
    "ReIDGallery", ReIDGallery,
    exposed=("match_or_register", "size"),
)


def _role_from_name(name: str) -> str:
    n = name.lower()
    if "entry" in n:
        return "entry"
    if "billing" in n:
        return "billing"
    if "zone" in n:
        return "zone"
    # default — treat as a zone camera; safer than entry (no spurious ENTRY events).
    return "zone"


def _camera_id(role: str, path: Path) -> str:
    base = re.sub(r"[^a-zA-Z0-9]+", "_", path.stem).strip("_").upper()
    return f"CAM_{role.upper()}_{base}"


def _store_id_from_dir(d: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", d.name).upper().strip("_") or "STORE"


def _discover(stores: list[Path]) -> list[tuple[Path, str, str, str]]:
    """Returns (video_path, store_id, camera_id, role) tuples."""
    out: list[tuple[Path, str, str, str]] = []
    for sd in stores:
        if not sd.is_dir():
            logger.warning("store dir not found: {}", sd)
            continue
        sid = _store_id_from_dir(sd)
        for vid in sorted(sd.glob("*.mp4")):
            role = _role_from_name(vid.name)
            cid = _camera_id(role, vid)
            out.append((vid, sid, cid, role))
    return out


def _wait_for_api(url: str, attempts: int = 10) -> bool:
    for i in range(attempts):
        try:
            if httpx.get(f"{url}/health", timeout=2.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.5)
    return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Apex Retail CV pipeline")
    p.add_argument("--api", default=os.environ.get("API_BASE_URL", "http://127.0.0.1:8000"))
    p.add_argument("--stores", nargs="+", default=["Store 1", "Store 2"],
                   help="Store directories (relative to CWD or absolute).")
    p.add_argument("--workers", type=int,
                   default=int(os.environ.get("NUM_WORKERS", 4)))
    p.add_argument("--weights", default=os.environ.get("YOLO_WEIGHTS", "yolov8n.pt"))
    p.add_argument("--reid-backbone", default=os.environ.get("REID_BACKBONE", "osnet_x0_25"))
    p.add_argument("--device", default="cpu")
    p.add_argument("--batch-size", type=int, default=8)
    p.add_argument("--stride", type=int, default=5,
                   help="Process every Nth frame (1 = every frame).")
    p.add_argument("--max-frames", type=int, default=None,
                   help="Hard cap on processed frames per camera (smoke testing).")
    p.add_argument("--no-reid", action="store_true",
                   help="Disable OSNet embedding (no cross-camera identity).")
    p.add_argument("--cameras", nargs="*", default=None,
                   help="Filter to camera_ids containing any of these substrings.")
    p.add_argument("--store-id", default=None,
                   help="Override the derived store_id (useful to align with POS data, "
                        "e.g. `--store-id STORE_BLR_002`).")
    p.add_argument("--anchor-ts", default=None,
                   help="ISO-8601 UTC anchor timestamp for the clip start "
                        "(default 2026-04-10T10:00:00Z).")
    p.add_argument("--realtime", action="store_true",
                   help="Pace processing to video FPS (Part E live-dashboard bonus).")
    args = p.parse_args(argv)

    logger.info("api={} workers={} stride={} max_frames={}",
                args.api, args.workers, args.stride, args.max_frames)
    if not _wait_for_api(args.api):
        logger.error("API at {} unreachable", args.api)
        return 1

    store_dirs = [Path(s) for s in args.stores]
    cameras = _discover(store_dirs)
    if args.cameras:
        cameras = [c for c in cameras
                   if any(sub.lower() in c[2].lower() for sub in args.cameras)]
    if not cameras:
        logger.error("no cameras discovered in: {}", args.stores)
        return 2
    logger.info("discovered {} cameras:", len(cameras))
    for vid, sid, cid, role in cameras:
        logger.info("  {} | {} | {} | {}", sid, cid, role, vid)

    # Shared Re-ID gallery (one per run).
    gm = _GalleryManager()
    gm.start()
    gallery = gm.ReIDGallery()  # type: ignore[attr-defined]

    anchor_ts = None
    if args.anchor_ts:
        from datetime import datetime
        anchor_ts = datetime.fromisoformat(args.anchor_ts.replace("Z", "+00:00"))

    cfg = WorkerConfig(
        api_base_url=args.api,
        yolo_weights=args.weights,
        reid_backbone=args.reid_backbone,
        device=args.device,
        batch_size=args.batch_size,
        stride=args.stride,
        max_frames=args.max_frames,
        enable_reid=not args.no_reid,
        store_id_override=args.store_id,
        anchor_ts=anchor_ts,
        realtime=args.realtime,
    )

    specs = [
        CameraSpec(store_id=sid, camera_id=cid, role=role, video_path=vid)
        for vid, sid, cid, role in cameras
    ]

    total: dict[str, int] = {"frames": 0, "detections": 0, "events": 0}
    with ProcessPoolExecutor(max_workers=min(args.workers, len(specs))) as ex:
        futures = {ex.submit(run_worker, s, cfg, gallery): s for s in specs}
        for fut in as_completed(futures):
            spec = futures[fut]
            try:
                stats = fut.result()
                logger.success("done {}: {}", spec.camera_id, stats)
                for k in ("frames", "detections", "events"):
                    total[k] += stats.get(k, 0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("worker {} failed: {}", spec.camera_id, exc)

    gm.shutdown()
    logger.success("pipeline complete: {}", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
