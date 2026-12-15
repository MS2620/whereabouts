"""Normalisation of Overland and OwnTracks telemetry payloads into raw point dicts."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


def _parse_iso_ts(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return None
        return int(number)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # JSON permits NaN/Infinity literals; store them as "unknown" rather than letting a
    # non-finite value reach SQLite, the UI snapshot or a distance calculation.
    return number if math.isfinite(number) else None


def _battery(value: Any) -> float | None:
    pct = _as_float(value)
    if pct is None:
        return None
    if 0.0 < pct <= 1.0:
        pct *= 100.0
    return round(max(0.0, min(100.0, pct)), 1)


def _activity(value: Any) -> str | None:
    if isinstance(value, (list, tuple)) and value:
        value = value[0]
    if not value:
        return None
    text = str(value).strip().lower()
    return text or None


def _base_point(
    *,
    ts_utc: int | None,
    lat: float | None,
    lon: float | None,
    accuracy_m: float | None,
    speed_mps: float | None,
    bearing_deg: float | None,
    altitude_m: float | None,
    activity: str | None,
    battery_pct: float | None,
    is_charging: bool | None = None,
) -> dict[str, Any] | None:
    if ts_utc is None or lat is None or lon is None:
        return None
    try:
        ts_int = int(ts_utc)
    except (TypeError, ValueError, OverflowError):
        # e.g. NaN / Infinity / absurdly large timestamps from untrusted telemetry.
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return {
        "ts_utc": ts_int,
        "lat": lat,
        "lon": lon,
        "accuracy_m": accuracy_m,
        "speed_mps": speed_mps,
        "bearing_deg": bearing_deg,
        "altitude_m": altitude_m,
        "activity": activity,
        "battery_pct": battery_pct,
        "is_charging": is_charging,
    }


def parse_overland(payload: Any) -> list[dict[str, Any]]:
    """Parse an Overland GeoJSON batch (FeatureCollection / Feature / list)."""
    if payload is None:
        return []
    features: list[Any] = []
    if isinstance(payload, list):
        features = payload
    elif isinstance(payload, dict):
        if payload.get("type") == "FeatureCollection":
            features = payload.get("features") or []
        elif payload.get("type") == "Feature":
            features = [payload]
        elif isinstance(payload.get("locations"), list):
            features = payload["locations"]
        else:
            features = [payload]
    points: list[dict[str, Any]] = []
    for feature in features:
        if not isinstance(feature, dict):
            continue
        if feature.get("type") == "Feature":
            geometry = feature.get("geometry") or {}
            props = feature.get("properties") or {}
            coords = geometry.get("coordinates") or []
        else:
            geometry = {}
            props = feature
            coords = [feature.get("longitude"), feature.get("latitude")]
        if not isinstance(coords, (list, tuple)) or len(coords) < 2:
            continue
        lon = _as_float(coords[0])
        lat = _as_float(coords[1])
        ts = _parse_iso_ts(props.get("timestamp") or props.get("ts") or props.get("time"))
        charging = props.get("battery_state") or props.get("charging")
        if isinstance(charging, str):
            charging = charging.lower() in ("charging", "full", "plugged")
        elif charging is not None:
            charging = bool(charging)
        speed = _as_float(props.get("speed"))
        if speed is not None and speed < 0:
            # Overland reports -1 when CoreMotion has no speed fix; keep it unknown rather
            # than mislabelling the point as stopped.
            speed = None
        point = _base_point(
            ts_utc=ts,
            lat=lat,
            lon=lon,
            accuracy_m=_as_float(props.get("horizontal_accuracy") or props.get("accuracy")),
            speed_mps=speed,
            bearing_deg=_as_float(props.get("course") or props.get("bearing")),
            altitude_m=_as_float(props.get("altitude")),
            activity=_activity(props.get("motion") or props.get("activity")),
            battery_pct=_battery(props.get("battery_level") or props.get("battery")),
            is_charging=charging,
        )
        if point:
            points.append(point)
    return points


def parse_owntracks(payload: Any) -> list[dict[str, Any]]:
    """Parse an OwnTracks location message (single object or list of objects)."""
    if payload is None:
        return []
    items: list[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("locations"), list):
            items = payload["locations"]
        else:
            items = [payload]
    else:
        return []
    points: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        msg_type = item.get("_type", "location")
        if msg_type not in ("location", "waypoint", None):
            continue
        ts = item.get("tst")
        if isinstance(ts, str) and ts.isdigit():
            ts = int(ts)
        if ts is None:
            ts = _parse_iso_ts(item.get("timestamp") or item.get("created_at"))
        vel = _as_float(item.get("vel"))  # OwnTracks reports km/h
        speed_mps = None if vel is None or vel < 0 else vel / 3.6
        charging = item.get("batt_charging") if "batt_charging" in item else item.get("bs")
        if isinstance(charging, str):
            charging = charging.lower() in ("charging", "full", "plugged")
        elif charging is not None:
            charging = bool(charging)
        point = _base_point(
            ts_utc=ts,
            lat=_as_float(item.get("lat")),
            lon=_as_float(item.get("lon")),
            accuracy_m=_as_float(item.get("acc")),
            speed_mps=speed_mps,
            bearing_deg=_as_float(item.get("cog") or item.get("bear")),
            altitude_m=_as_float(item.get("alt")),
            activity=_activity(item.get("motion") or item.get("activity")),
            battery_pct=_battery(item.get("batt")),
            is_charging=charging,
        )
        if point:
            points.append(point)
    return points
