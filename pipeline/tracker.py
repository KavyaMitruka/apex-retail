"""ByteTrack tracker (via ultralytics' bundled implementation).

ultralytics ships ByteTrack as part of `model.track(...)`. We *could* call
that API directly, but we want full control of the frame buffer (for
batched YOLO inference), so we use ultralytics' standalone BYTETracker
class fed with the detections we already have.

Falls back to a tiny in-house IoU tracker if `ultralytics.trackers` is
unavailable for any reason — this keeps the pipeline runnable in heavily
sliced environments.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

from pipeline.detect import Detection


@dataclass(slots=True)
class Track:
    track_id: int
    bbox_xyxy: tuple[float, float, float, float]
    confidence: float


class ByteTrackAdapter:
    """Wraps ultralytics' BYTETracker. One instance per camera."""

    def __init__(self, frame_rate: int = 30) -> None:
        try:
            from ultralytics.trackers.byte_tracker import BYTETracker
            from types import SimpleNamespace
            args = SimpleNamespace(
                track_high_thresh=0.5,
                track_low_thresh=0.1,
                new_track_thresh=0.6,
                track_buffer=30,
                match_thresh=0.8,
                fuse_score=True,
            )
            self._tracker = BYTETracker(args, frame_rate=frame_rate)
            self._backend = "bytetrack"
        except Exception:
            # Fallback: greedy IoU tracker (good enough for sanity tests).
            self._tracker = _IoUTracker()
            self._backend = "iou"

    @property
    def backend(self) -> str:
        return self._backend

    def update(self, detections: Sequence[Detection], img_shape: tuple[int, int]) -> list[Track]:
        if self._backend == "iou":
            return self._tracker.update(detections)  # type: ignore[union-attr]

        # ByteTrack expects an ndarray (N, 6): [x1,y1,x2,y2,conf,cls]
        if not detections:
            arr = np.empty((0, 6), dtype=np.float32)
        else:
            arr = np.array(
                [[*d.bbox_xyxy, d.confidence, 0.0] for d in detections],
                dtype=np.float32,
            )
        # ultralytics BYTETracker wants a Results-like object; we mimic it.
        from types import SimpleNamespace
        res = SimpleNamespace(
            xyxy=arr[:, :4], conf=arr[:, 4], cls=arr[:, 5],
            xywhr=None,
        )
        tracks_np = self._tracker.update(res, None)  # type: ignore[union-attr]
        out: list[Track] = []
        for t in tracks_np:
            # ultralytics returns [x1,y1,x2,y2,track_id,conf,cls,idx]
            out.append(Track(
                track_id=int(t[4]),
                bbox_xyxy=(float(t[0]), float(t[1]), float(t[2]), float(t[3])),
                confidence=float(t[5]),
            ))
        return out


# ---------------------------------------------------------------------------
# Fallback IoU tracker (only used if ultralytics BYTETracker import fails).
# ---------------------------------------------------------------------------
class _IoUTracker:
    def __init__(self, iou_thresh: float = 0.3, max_missed: int = 30) -> None:
        self.iou_thresh = iou_thresh
        self.max_missed = max_missed
        self._next_id = 1
        self._tracks: dict[int, dict] = {}

    @staticmethod
    def _iou(a, b) -> float:
        ax1, ay1, ax2, ay2 = a
        bx1, by1, bx2, by2 = b
        inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * max(0.0, min(ay2, by2) - max(ay1, by1))
        ua = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
        return inter / ua if ua > 0 else 0.0

    def update(self, detections: Sequence[Detection]) -> list[Track]:
        out: list[Track] = []
        assigned: set[int] = set()
        for d in detections:
            best_id, best_iou = None, self.iou_thresh
            for tid, t in self._tracks.items():
                if tid in assigned:
                    continue
                i = self._iou(d.bbox_xyxy, t["bbox"])
                if i > best_iou:
                    best_iou, best_id = i, tid
            if best_id is None:
                best_id = self._next_id
                self._next_id += 1
            self._tracks[best_id] = {"bbox": d.bbox_xyxy, "missed": 0}
            assigned.add(best_id)
            out.append(Track(track_id=best_id, bbox_xyxy=d.bbox_xyxy, confidence=d.confidence))
        # Age unmatched tracks.
        for tid in list(self._tracks):
            if tid not in assigned:
                self._tracks[tid]["missed"] += 1
                if self._tracks[tid]["missed"] > self.max_missed:
                    del self._tracks[tid]
        return out
