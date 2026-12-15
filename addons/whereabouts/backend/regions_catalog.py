"""Worldwide Geofabrik extract catalog and region selection helpers.

The catalog lives in ``data/geofabrik_regions.json`` and is shared (in a reduced
form) with the cloud worker via ``tools/sync_allowed_regions.py``. This module
only reads it; every accessor returns fresh copies so callers can enrich the
dicts without poisoning the cache.
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).resolve().parent / "data" / "geofabrik_regions.json"

MIN_ZOOM = 3.5
MAX_ZOOM = 10.5


@lru_cache(maxsize=1)
def _load_regions() -> tuple[dict[str, Any], ...]:
    with DATA_PATH.open(encoding="utf-8") as handle:
        raw = json.load(handle)
    return tuple(raw)


@lru_cache(maxsize=1)
def _index() -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in _load_regions()}


def _copy(item: dict[str, Any]) -> dict[str, Any]:
    """Shallow copy with its own bbox list, so callers can mutate freely."""
    out = dict(item)
    out["bbox"] = list(item["bbox"])
    return out


def all_regions() -> list[dict[str, Any]]:
    """Return every catalog entry as a fresh copy."""
    return [_copy(item) for item in _load_regions()]


def get_region(region_id: str) -> dict[str, Any] | None:
    """Return a copy of one region, or ``None`` when the id is unknown."""
    item = _index().get(region_id)
    return _copy(item) if item is not None else None


def is_valid_region_id(region_id: str) -> bool:
    return isinstance(region_id, str) and region_id in _index()


def _bbox_area(bbox: list[float] | tuple[float, ...]) -> float:
    min_lon, min_lat, max_lon, max_lat = bbox
    return float(max_lon - min_lon) * float(max_lat - min_lat)


def suggest_regions_for_point(lat: float, lon: float) -> list[dict[str, Any]]:
    """Return regions whose bbox contains the point, tightest match first."""
    matches: list[tuple[float, dict[str, Any]]] = []
    for item in _load_regions():
        min_lon, min_lat, max_lon, max_lat = item["bbox"]
        if min_lon <= lon <= max_lon and min_lat <= lat <= max_lat:
            matches.append((_bbox_area(item["bbox"]), item))
    matches.sort(key=lambda pair: (pair[0], pair[1]["id"]))
    return [_copy(item) for _, item in matches]


def bbox_center_and_zoom(bbox: list[float] | tuple[float, float, float, float]) -> dict[str, Any]:
    """Return the map center ``[lon, lat]`` and a clamped zoom for a bbox."""
    min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox)
    if not (min_lon < max_lon and min_lat < max_lat):
        raise ValueError(f"invalid bbox: {bbox!r}")
    lon_span = max_lon - min_lon
    lat_span = max_lat - min_lat
    span = max(lon_span, lat_span)
    # A ~1 degree span (a metro area) maps to the max zoom, ~90 degrees (a
    # continent) to the min zoom, on a logarithmic curve in between.
    reference_span = max(span, 1.0)
    zoom = MAX_ZOOM - (MAX_ZOOM - MIN_ZOOM) * (math.log2(reference_span) / math.log2(90.0))
    zoom = max(MIN_ZOOM, min(MAX_ZOOM, round(zoom, 2)))
    return {
        "center": [round((min_lon + max_lon) / 2.0, 4), round((min_lat + max_lat) / 2.0, 4)],
        "zoom": zoom,
    }


def seed_popular_regions() -> list[dict[str, Any]]:
    """Return the curated list of popular starter regions."""
    return [_copy(item) for item in _load_regions() if item.get("seed_popular")]
