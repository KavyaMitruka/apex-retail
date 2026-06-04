"""Lightweight staff-vs-customer classifier (Phase 1 interface sketch).

Design rationale (vs. a heavy VLM):
  Apex Retail staff wear branded uniforms (typically a consistent torso colour
  and visible name-badge). We exploit that with a 3-feature heuristic:

    1. Dominant HSV hue of the torso bbox slice (upper 40% of person bbox)
       compared to a small calibration set of uniform-colour centroids per
       store (configured in zones.yaml extension).
    2. Bbox aspect ratio + standing time near POS/back-office zones over the
       last N seconds — staff loiter behind the billing counter polygon.
    3. Re-ID embedding cosine-distance against a small "staff gallery"
       bootstrapped from the first day of footage.

This is ~50 µs per detection (cv2.calcHist + dot product) vs. ~80 ms for a
VLM call — three orders of magnitude faster and runs on CPU.

Phase 4 fills in `classify()`; here we expose the interface.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(slots=True)
class StaffSignal:
    is_staff: bool
    confidence: float   # 0..1
    reason: str         # "uniform_hue" | "pos_dwell" | "reid_gallery" | "none"


def classify(
    frame_bgr: np.ndarray,
    bbox_xyxy: tuple[float, float, float, float],
    uniform_hue_deg: float | None = None,  # configured per-store, 0..180 (OpenCV)
    hue_tolerance_deg: float = 12.0,
    saturation_min: int = 80,
    value_min: int = 50,
) -> StaffSignal:
    """Cheap HSV-based staff gate (~50 µs per detection on CPU).

    Strategy:
        1. Take the *upper 40%* of the bbox — torso region where the
           uniform colour is most consistent (head/legs are noise).
        2. Mask to reasonably saturated, well-lit pixels (skin/shadow drop).
        3. Compute the modal hue. If it's within `hue_tolerance_deg` of the
           configured uniform hue, mark as staff.

    Returning ``is_staff=False`` is the safe default — under-counting staff
    means slight inflation of customer metrics, which is preferable to
    silently excluding real customers.
    """
    if uniform_hue_deg is None:
        # Store didn't configure a uniform colour; assume customer.
        return StaffSignal(False, 0.0, "no_uniform_config")

    import cv2

    x1, y1, x2, y2 = (int(v) for v in bbox_xyxy)
    x1, y1 = max(0, x1), max(0, y1)
    x2 = min(frame_bgr.shape[1], x2)
    y2 = min(frame_bgr.shape[0], y2)
    if x2 - x1 < 8 or y2 - y1 < 16:
        return StaffSignal(False, 0.0, "bbox_too_small")

    h = y2 - y1
    torso = frame_bgr[y1 + int(0.10 * h):y1 + int(0.50 * h), x1:x2]
    if torso.size == 0:
        return StaffSignal(False, 0.0, "empty_torso")

    hsv = cv2.cvtColor(torso, cv2.COLOR_BGR2HSV)
    mask = (hsv[..., 1] >= saturation_min) & (hsv[..., 2] >= value_min)
    if not mask.any():
        return StaffSignal(False, 0.0, "low_saturation")

    hist = cv2.calcHist([hsv], [0], mask.astype(np.uint8), [180], [0, 180])
    modal_hue = float(int(np.argmax(hist)))

    # Hue is circular (0 == 180). Compute minimum angular distance.
    diff = min(
        abs(modal_hue - uniform_hue_deg),
        180.0 - abs(modal_hue - uniform_hue_deg),
    )
    if diff <= hue_tolerance_deg:
        # Linear confidence: 1.0 at perfect match, 0 at tolerance edge.
        return StaffSignal(True, 1.0 - diff / hue_tolerance_deg, "uniform_hue")
    return StaffSignal(False, 0.0, "hue_mismatch")
