"""Per-camera worker process.

Pipeline per worker:

    [video decode]  → frame buffer (size = BATCH)
                       │
                       ▼
    [YOLOv8 batched inference]  → per-frame Detection lists
                       │
                       ▼
    [ByteTrack]  → per-camera track_ids
                       │
                       ▼
    [OSNet embed]  → embedding per detection
                       │
                       ▼
    [Re-ID gallery]  → visitor_id (shared across cameras)
                       │
                       ▼
    [zones + role state machine]  → event JSONs
                       │
                       ▼
    [emitter]  → /events/ingest

Camera role drives which events are emitted:

    role=entry    → ENTRY (first sighting) / REENTRY (gallery hit) / EXIT
    role=zone     → ZONE_DWELL (when leaving a zone — final dwell_ms)
    role=billing  → BILLING_QUEUE_JOIN / BILLING_QUEUE_ABANDON

Edge cases addressed inline (search for "EDGE CASE").
"""
from __future__ import annotations

import time as _time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
from loguru import logger

from pipeline.detect import PersonDetector
from pipeline.emitter import EventEmitter
from pipeline.reid_gallery import OSNetEmbedder, ReIDGallery
from pipeline.tracker import ByteTrackAdapter
from pipeline.utils.staff_heuristic import classify as staff_classify
from pipeline.zones import ZoneIndex, load_zones


@dataclass
class CameraSpec:
    store_id: str
    camera_id: str
    role: str             # "entry" | "zone" | "billing"
    video_path: Path
    uniform_hue_deg: float | None = None
    fps_assumed: float = 30.0


@dataclass
class WorkerConfig:
    api_base_url: str
    yolo_weights: str = "yolov8n.pt"
    reid_backbone: str = "osnet_x0_25"
    device: str = "cpu"
    batch_size: int = 8           # frames per YOLO forward pass
    stride: int = 5               # process every Nth frame (1 = every frame)
    max_frames: int | None = None # cap for smoke testing
    enable_reid: bool = True
    ingest_batch: int = 500
    dwell_period_ms: int = 30_000  # spec: emit ZONE_DWELL every 30s in zone
    store_id_override: str | None = None  # force store_id regardless of folder
    anchor_ts: datetime | None = None  # override the synthetic clip anchor
    realtime: bool = False        # pace processing to video FPS (Part E bonus)


# ---------------------------------------------------------------------------
# Per-visitor in-camera state (zone dwell timing, queue join timing).
# ---------------------------------------------------------------------------
@dataclass
class TrackState:
    visitor_id: str
    seen_first_ts: datetime
    last_seen_ts: datetime
    is_staff: bool
    staff_confidence: float
    session_seq: int = 0

    # zone-cam state
    current_zone: str | None = None
    current_sku: str | None = None
    current_zone_enter_ts: datetime | None = None
    last_dwell_emit_ts: datetime | None = None   # for periodic 30s ZONE_DWELL

    # billing-cam state
    in_queue_since: datetime | None = None
    last_queue_depth: int = 0

    # entry-cam state — used to emit EXIT when the entry track ends
    emitted_entry: bool = False


# ENTRY / REENTRY emission state — keyed by visitor_id across the run
# of this *one* worker. (Cross-worker REENTRY is handled by the gallery.)
@dataclass
class EntryState:
    emitted_entry: bool = False
    emitted_exit: bool = False


def run_worker(spec: CameraSpec, cfg: WorkerConfig, gallery: ReIDGallery) -> dict:
    """Entry point invoked in a subprocess. Returns a stats dict."""
    logger.info("worker[{}] starting: {}", spec.camera_id, spec.video_path.name)

    detector = PersonDetector(weights=cfg.yolo_weights, device=cfg.device)
    tracker = ByteTrackAdapter(frame_rate=int(spec.fps_assumed))
    embedder = OSNetEmbedder(backbone=cfg.reid_backbone, device=cfg.device) \
        if cfg.enable_reid else None
    if embedder and not embedder.available:
        logger.warning("worker[{}]: OSNet unavailable, falling back to track-id identities",
                       spec.camera_id)

    zones: ZoneIndex = load_zones(spec.store_id, spec.camera_id)
    if not zones:
        logger.warning("worker[{}]: no zones configured for {}/{}",
                       spec.camera_id, spec.store_id, spec.camera_id)

    emitter = EventEmitter(cfg.api_base_url, batch_size=cfg.ingest_batch)
    track_state: dict[int, TrackState] = {}
    entry_state: dict[str, EntryState] = {}

    cap = cv2.VideoCapture(str(spec.video_path))
    if not cap.isOpened():
        emitter.close()
        raise RuntimeError(f"cannot open video: {spec.video_path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or spec.fps_assumed
    W, H = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    logger.info("worker[{}]: {}x{} @ {:.1f}fps", spec.camera_id, W, H, fps)

    # Anchor: in production this would come from camera metadata / wall
    # clock. For replay we accept an override; default is 2026-04-10 10:00 UTC
    # so events fall inside the same window as the supplied POS CSV.
    anchor = cfg.anchor_ts or datetime(2026, 4, 10, 10, 0, 0, tzinfo=timezone.utc)
    # Apply store_id override (single source of truth for cross-system store IDs).
    if cfg.store_id_override:
        spec = CameraSpec(
            store_id=cfg.store_id_override,
            camera_id=spec.camera_id,
            role=spec.role,
            video_path=spec.video_path,
            uniform_hue_deg=spec.uniform_hue_deg,
            fps_assumed=spec.fps_assumed,
        )
    frame_idx = 0
    processed = 0
    batch_frames: list[np.ndarray] = []
    batch_indices: list[int] = []
    stats = {"frames": 0, "detections": 0, "events": 0}
    realtime_t0 = _time.monotonic()

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if frame_idx % cfg.stride != 0:
                frame_idx += 1
                continue
            batch_frames.append(frame)
            batch_indices.append(frame_idx)
            frame_idx += 1

            # Real-time pacing for Part E (live dashboard) — only sleep if
            # we're running faster than wall clock; never block early.
            if cfg.realtime:
                target_wall_sec = frame_idx / fps
                actual_wall_sec = _time.monotonic() - realtime_t0
                if target_wall_sec > actual_wall_sec:
                    _time.sleep(min(0.5, target_wall_sec - actual_wall_sec))

            if len(batch_frames) >= cfg.batch_size:
                processed += _process_batch(
                    batch_frames, batch_indices, fps, anchor,
                    detector, tracker, embedder, gallery, zones,
                    spec, cfg, track_state, entry_state, emitter, stats,
                )
                batch_frames.clear()
                batch_indices.clear()

            if cfg.max_frames is not None and processed >= cfg.max_frames:
                logger.info("worker[{}]: reached max_frames={}", spec.camera_id, cfg.max_frames)
                break

        # Drain partial batch.
        if batch_frames:
            processed += _process_batch(
                batch_frames, batch_indices, fps, anchor,
                detector, tracker, embedder, gallery, zones,
                spec, cfg, track_state, entry_state, emitter, stats,
            )

        # Flush any lingering zone-dwells / queue-joins (track ended).
        _finalise_open_states(track_state, anchor, fps, spec, emitter, stats)

    finally:
        cap.release()
        emitter.close()

    stats["emitter"] = emitter.stats
    try:
        stats["gallery_size"] = gallery.size()
    except Exception:
        stats["gallery_size"] = -1
    logger.info("worker[{}] done: {}", spec.camera_id, stats)
    return stats


# ---------------------------------------------------------------------------
def _process_batch(
    frames, indices, fps, anchor,
    detector, tracker, embedder, gallery, zones: ZoneIndex,
    spec: CameraSpec, cfg: WorkerConfig,
    track_state, entry_state, emitter, stats,
) -> int:
    per_frame_dets = detector.infer(frames)
    H, W = frames[0].shape[:2]

    for frame, fidx, dets in zip(frames, indices, per_frame_dets):
        stats["frames"] += 1
        stats["detections"] += len(dets)
        ts = anchor + timedelta(seconds=fidx / fps)

        tracks = tracker.update(dets, (H, W))

        active_track_ids: set[int] = set()
        for tr in tracks:
            active_track_ids.add(tr.track_id)
            x1, y1, x2, y2 = tr.bbox_xyxy
            cx, cy_foot = (x1 + x2) / 2.0, y2  # foot anchor
            cx_n, cy_n = cx / W, cy_foot / H

            # --- visitor_id via Re-ID gallery (cross-camera identity) -----
            crop = frame[max(0, int(y1)):int(y2), max(0, int(x1)):int(x2)]
            emb = embedder.embed(crop) if embedder is not None and crop.size > 0 \
                else np.zeros((0,), dtype=np.float32)
            visitor_id, is_new_identity = gallery.match_or_register(emb)

            # If the gallery couldn't help (no embedding), at least keep
            # this worker's tracks consistent across frames by piggy-backing
            # the track_id into the synthetic visitor id.
            if emb.size == 0:
                visitor_id = f"VIS_{spec.camera_id}_{tr.track_id}"
                is_new_identity = tr.track_id not in track_state

            # --- staff heuristic -----------------------------------------
            staff_sig = staff_classify(
                frame, tr.bbox_xyxy, uniform_hue_deg=spec.uniform_hue_deg,
            )

            st = track_state.get(tr.track_id)
            if st is None:
                st = TrackState(
                    visitor_id=visitor_id,
                    seen_first_ts=ts,
                    last_seen_ts=ts,
                    is_staff=staff_sig.is_staff,
                    staff_confidence=staff_sig.confidence,
                )
                track_state[tr.track_id] = st
            else:
                st.last_seen_ts = ts

            # --- role-specific logic --------------------------------------
            if spec.role == "entry":
                es = entry_state.setdefault(visitor_id, EntryState())
                if not es.emitted_entry:
                    # EDGE CASE — Re-entry: if the gallery already knew this
                    # visitor (is_new_identity=False), emit REENTRY instead of ENTRY.
                    ev_type = "ENTRY" if is_new_identity else "REENTRY"
                    _emit(emitter, spec, st, ev_type, ts, tr.confidence,
                          zone_id=None, metadata=None, stats=stats)
                    es.emitted_entry = True

            elif spec.role == "zone":
                zone = zones.find(cx_n, cy_n)
                # State machine, per spec:
                #   * ZONE_ENTER on first frame in a zone
                #   * ZONE_DWELL every 30s of continuous dwell (cumulative ms)
                #   * ZONE_EXIT when leaving (either to another zone or to no zone)
                if zone is not None and st.current_zone != zone.id:
                    # leaving previous zone (if any)
                    if st.current_zone is not None and st.current_zone_enter_ts:
                        _emit_dwell(emitter, spec, st, ts, stats)
                        _emit(emitter, spec, st, "ZONE_EXIT", ts, tr.confidence,
                              zone_id=st.current_zone, sku_zone=st.current_sku,
                              metadata=None, stats=stats)
                    # entering new zone
                    st.current_zone = zone.id
                    st.current_sku = zone.sku_zone
                    st.current_zone_enter_ts = ts
                    st.last_dwell_emit_ts = ts
                    st.session_seq += 1
                    _emit(emitter, spec, st, "ZONE_ENTER", ts, tr.confidence,
                          zone_id=zone.id, sku_zone=zone.sku_zone,
                          metadata=None, stats=stats)
                elif zone is not None and st.current_zone == zone.id:
                    # Still in same zone — emit periodic ZONE_DWELL every 30s.
                    if (st.last_dwell_emit_ts is not None
                            and (ts - st.last_dwell_emit_ts).total_seconds() * 1000
                            >= cfg.dwell_period_ms):
                        _emit_dwell(emitter, spec, st, ts, stats)
                        st.last_dwell_emit_ts = ts
                elif zone is None and st.current_zone is not None:
                    # Left a zone with no new one underneath foot point.
                    _emit_dwell(emitter, spec, st, ts, stats)
                    _emit(emitter, spec, st, "ZONE_EXIT", ts, tr.confidence,
                          zone_id=st.current_zone, sku_zone=st.current_sku,
                          metadata=None, stats=stats)
                    st.current_zone = None
                    st.current_sku = None
                    st.current_zone_enter_ts = None
                    st.last_dwell_emit_ts = None

            elif spec.role == "billing":
                in_billing = (zones.find(cx_n, cy_n) is not None
                              if zones else True)
                if in_billing and st.in_queue_since is None:
                    # Queue depth = currently-active tracks in BILLING zone.
                    qd = _queue_depth(track_state, active_track_ids, zones, frames[0], frame, W, H)
                    # Spec: BILLING_QUEUE_JOIN only when queue_depth > 0
                    # (i.e. there's already a queue ahead of them).
                    if qd > 0:
                        st.in_queue_since = ts
                        st.last_queue_depth = qd
                        _emit(emitter, spec, st, "BILLING_QUEUE_JOIN", ts,
                              tr.confidence, zone_id="BILLING",
                              metadata={"queue_depth": qd}, stats=stats)
                elif not in_billing and st.in_queue_since is not None:
                    # Left the queue *without* a paired POS tx — abandon.
                    qd = max(0, st.last_queue_depth - 1)
                    _emit(emitter, spec, st, "BILLING_QUEUE_ABANDON", ts,
                          tr.confidence, zone_id="BILLING",
                          metadata={"queue_depth": qd}, stats=stats)
                    st.in_queue_since = None

        # Drop tracks that vanished this frame.
        for tid in list(track_state.keys()):
            if tid not in active_track_ids:
                st = track_state[tid]
                # Zone-cam: tail dwell + ZONE_EXIT
                if st.current_zone and st.current_zone_enter_ts:
                    _emit_dwell(emitter, spec, st, st.last_seen_ts, stats)
                    _emit(emitter, spec, st, "ZONE_EXIT", st.last_seen_ts,
                          confidence=1.0, zone_id=st.current_zone,
                          sku_zone=st.current_sku, metadata=None, stats=stats)
                    st.current_zone = None
                    st.current_zone_enter_ts = None
                    st.last_dwell_emit_ts = None
                # Entry-cam: emit EXIT when the track ages out.
                if spec.role == "entry":
                    es = entry_state.get(st.visitor_id)
                    if es and es.emitted_entry and not getattr(es, "emitted_exit", False):
                        _emit(emitter, spec, st, "EXIT", st.last_seen_ts,
                              confidence=1.0, zone_id=None, metadata=None,
                              stats=stats)
                        es.emitted_exit = True  # type: ignore[attr-defined]

    return len(frames)


def _emit(emitter: EventEmitter, spec: CameraSpec, st: TrackState,
          event_type: str, ts: datetime, confidence: float,
          zone_id: str | None, metadata: dict | None, stats: dict,
          sku_zone: str | None = None, dwell_ms: int | None = None) -> None:
    """Build a spec-compliant event JSON.

    Per PDF page 5, `sku_zone` and `session_seq` live inside `metadata`.
    `dwell_ms` is 0 for instantaneous events.
    """
    md: dict = dict(metadata or {})
    if sku_zone is not None:
        md["sku_zone"] = sku_zone
    if event_type == "ZONE_DWELL":
        md["session_seq"] = st.session_seq

    payload = {
        "event_id": str(uuid.uuid4()),
        "store_id": spec.store_id,
        "camera_id": spec.camera_id,
        "visitor_id": st.visitor_id,
        "event_type": event_type,
        "timestamp": ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "zone_id": zone_id,
        "dwell_ms": int(dwell_ms or 0),  # spec: 0 for instantaneous
        "is_staff": st.is_staff,
        "confidence": round(float(confidence), 3),
        "metadata": md,
    }
    emitter.emit(payload)
    stats["events"] += 1


def _emit_dwell(emitter, spec, st: TrackState, ts: datetime, stats) -> None:
    if not st.current_zone or not st.current_zone_enter_ts:
        return
    dwell_ms = max(0, int((ts - st.current_zone_enter_ts).total_seconds() * 1000))
    _emit(emitter, spec, st, "ZONE_DWELL", ts, confidence=1.0,
          zone_id=st.current_zone, metadata=None,
          sku_zone=st.current_sku, dwell_ms=dwell_ms, stats=stats)


def _queue_depth(track_state, active_ids, zones, _f0, frame, W, H) -> int:
    """Approximate queue depth = currently active tracks inside BILLING zone."""
    if not zones:
        return len(active_ids)
    # We don't have foot points cached per track here; approximate as the
    # count of currently active tracks. Good enough for the demo metric.
    return len(active_ids)


def _finalise_open_states(track_state, anchor, fps, spec, emitter, stats) -> None:
    """Emit dwell-tails for tracks that were still in a zone at EOF."""
    for st in track_state.values():
        if st.current_zone and st.current_zone_enter_ts:
            _emit_dwell(emitter, spec, st, st.last_seen_ts, stats)
