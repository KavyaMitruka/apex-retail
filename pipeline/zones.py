"""Zone definitions + point-in-polygon hit-tests.

Zone polygons are stored in `pipeline/config/zones.yaml` per (store, camera)
in normalised image coordinates [0,1] so they're resolution-independent.

We pre-build shapely Polygons once per worker for ~1µs hit-tests.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml
from shapely.geometry import Point, Polygon

ZONES_PATH = Path(__file__).parent / "config" / "zones.yaml"


@dataclass(slots=True, frozen=True)
class Zone:
    id: str
    polygon: Polygon
    sku_zone: str | None = None


class ZoneIndex:
    """Per-camera collection of zones with a fast point lookup."""

    __slots__ = ("zones",)

    def __init__(self, zones: list[Zone]) -> None:
        self.zones = zones

    def find(self, x_norm: float, y_norm: float) -> Zone | None:
        """Return the first zone containing the point, or None."""
        p = Point(x_norm, y_norm)
        for z in self.zones:
            if z.polygon.covers(p):  # covers() includes boundary
                return z
        return None

    def __iter__(self) -> Iterable[Zone]:  # type: ignore[override]
        return iter(self.zones)

    def __bool__(self) -> bool:
        return bool(self.zones)


def load_zones(store_id: str, camera_id: str, path: Path = ZONES_PATH) -> ZoneIndex:
    """Load zones for a (store, camera) pair from the YAML config."""
    if not path.exists():
        return ZoneIndex([])
    cfg = yaml.safe_load(path.read_text()) or {}
    store_cfg = cfg.get(store_id) or {}
    cam_cfg = store_cfg.get(camera_id) or []
    zones = [
        Zone(
            id=z["id"],
            polygon=Polygon(z["polygon"]),
            sku_zone=z.get("sku_zone"),
        )
        for z in cam_cfg
    ]
    return ZoneIndex(zones)
