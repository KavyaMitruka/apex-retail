"""YOLOv8 person detector with frame batching.

We wrap ultralytics' `YOLO` so the rest of the pipeline doesn't depend on
ultralytics directly (easier to swap to YOLOv9 or RT-DETR later).

The model is loaded *lazily* inside the worker process — never at import
time — because spawning a subprocess with a pre-loaded torch model leaks
file descriptors on macOS.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass(slots=True)
class Detection:
    """One person detection in a frame."""
    bbox_xyxy: tuple[float, float, float, float]  # absolute pixel coords
    confidence: float
    track_id: int | None = None


class PersonDetector:
    """Thin wrapper around ultralytics YOLO.

    Frame-batches as many frames as the caller passes in one `infer` call.
    For best throughput on CPU, pass 4–8 frames per call.

    Edge case — Group entry: we always emit one Detection per detected
    person (one bbox = one track candidate). The downstream tracker keeps
    them separate so a group of 4 entering simultaneously yields 4
    ENTRY/REENTRY events, never 1.
    """

    PERSON_CLASS_ID = 0  # COCO 'person'

    def __init__(
        self,
        weights: str = "yolov8n.pt",
        device: str = "cpu",
        conf: float = 0.4,
        iou: float = 0.5,
        imgsz: int = 640,
    ) -> None:
        from ultralytics import YOLO  # lazy
        self.model = YOLO(weights)
        self.device = device
        self.conf = conf
        self.iou = iou
        self.imgsz = imgsz

    def infer(self, frames: Sequence[np.ndarray]) -> list[list[Detection]]:
        """Run a single batched forward pass; return per-frame detection lists."""
        if not frames:
            return []
        results = self.model.predict(
            source=list(frames),
            classes=[self.PERSON_CLASS_ID],
            conf=self.conf,
            iou=self.iou,
            imgsz=self.imgsz,
            device=self.device,
            verbose=False,
        )
        out: list[list[Detection]] = []
        for r in results:
            dets: list[Detection] = []
            if r.boxes is not None and len(r.boxes) > 0:
                xyxy = r.boxes.xyxy.cpu().numpy()
                confs = r.boxes.conf.cpu().numpy()
                for box, c in zip(xyxy, confs):
                    dets.append(Detection(
                        bbox_xyxy=(float(box[0]), float(box[1]),
                                   float(box[2]), float(box[3])),
                        confidence=float(c),
                    ))
            out.append(dets)
        return out
