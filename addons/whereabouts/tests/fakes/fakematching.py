"""Deterministic stand-in for backend.matching used in synthetic validation."""
from __future__ import annotations

import math
from typing import Any

from backend.geo import KMH_TO_MPH, MPS_TO_MPH, encode_polyline6, haversine_m


def _kmh_to_uk_mph(kmh: float | None) -> int | None:
    if not kmh:
        return None
    mph = kmh * KMH_TO_MPH
    for limit in (20, 30, 40, 50, 60, 70):
        if mph <= limit + 3:
            return limit
    return 70


async def live_match(points: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
    latest = points[-1]
    prev = points[-2] if len(points) > 1 else latest
    bearing = 0.0
    dlat = latest["lat"] - prev["lat"]
    dlon = latest["lon"] - prev["lon"]
    if dlat or dlon:
        bearing = (math.degrees(math.atan2(dlon * math.cos(math.radians(latest["lat"])), dlat)) + 360) % 360
    snapped_lat = round(latest["lat"] + 0.00005, 6)
    snapped_lon = round(latest["lon"] + 0.00005, 6)
    trail = [[round(p["lon"], 6), round(p["lat"], 6)] for p in points][-50:]
    return {
        "last_snapped_lat": snapped_lat,
        "last_snapped_lon": snapped_lon,
        "last_bearing": round(bearing, 1),
        "last_road_name": "A96",
        "speed_limit_mph": 60,
        "trail": trail,
    }


async def locate_road(lat: float, lon: float, options: dict[str, Any]) -> str | None:
    return "Fake Street"


async def match_trip(points: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
    if len(points) < 2:
        raise ValueError("need at least 2 points")
    tol_pct = float(options.get("speed_tolerance_pct", 10.0))
    tol_mph = float(options.get("speed_tolerance_mph", 2.0))
    limit_mph = 30
    distance = 0.0
    stopped = 0.0
    moving = 0.0
    max_mph = 0.0
    for prev, cur in zip(points, points[1:]):
        distance += haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
        dt = max(0, int(cur["ts_utc"]) - int(prev["ts_utc"]))
        speed = cur.get("speed_mps") or 0.0
        if speed < 0.45:
            stopped += dt
        else:
            moving += dt
        max_mph = max(max_mph, speed * MPS_TO_MPH)
    matched = []
    events = []
    excess_run: list[dict[str, Any]] = []
    for point in points:
        mph = round((point.get("speed_mps") or 0.0) * MPS_TO_MPH, 1)
        matched.append({**point, "speed_limit_mph": limit_mph, "observed_mph": mph})
        if mph > limit_mph * (1 + tol_pct / 100.0) + tol_mph:
            excess_run.append(point)
        else:
            if len(excess_run) >= 2 and int(excess_run[-1]["ts_utc"]) - int(excess_run[0]["ts_utc"]) >= 5:
                events.append(
                    {
                        "ts_utc": int(excess_run[0]["ts_utc"]),
                        "event_type": "speeding",
                        "lat": excess_run[0]["lat"],
                        "lon": excess_run[0]["lon"],
                        "road_name": "A96",
                        "observed_mph": max((p.get("speed_mps") or 0.0) for p in excess_run) * MPS_TO_MPH,
                        "limit_mph": limit_mph,
                        "duration_s": int(excess_run[-1]["ts_utc"]) - int(excess_run[0]["ts_utc"]),
                        "severity": "high",
                    }
                )
            excess_run = []
    if len(excess_run) >= 2 and int(excess_run[-1]["ts_utc"]) - int(excess_run[0]["ts_utc"]) >= 5:
        events.append(
            {
                "ts_utc": int(excess_run[0]["ts_utc"]),
                "event_type": "speeding",
                "lat": excess_run[0]["lat"],
                "lon": excess_run[0]["lon"],
                "road_name": "A96",
                "observed_mph": max((p.get("speed_mps") or 0.0) for p in excess_run) * MPS_TO_MPH,
                "limit_mph": limit_mph,
                "duration_s": int(excess_run[-1]["ts_utc"]) - int(excess_run[0]["ts_utc"]),
                "severity": "high",
            }
        )
    polyline = encode_polyline6([[p["lat"], p["lon"]] for p in points])
    return {
        "trip": {
            "travel_mode": "auto",
            "road_distance_m": round(distance, 1),
            "raw_distance_m": round(distance, 1),
            "total_duration_s": int(points[-1]["ts_utc"]) - int(points[0]["ts_utc"]),
            "moving_duration_s": int(moving),
            "stopped_duration_s": int(stopped),
            "avg_moving_mph": round((distance / 1609.344) / max(moving / 3600, 1e-9), 1),
            "max_speed_mph": round(max_mph, 1),
            "matched_polyline6": polyline,
            "match_confidence": 1.0,
            "start_place": options.get("start_place") or "Near A96",
            "end_place": options.get("end_place") or "Near A96",
            "road_summary_json": [{"road": "A96", "distance_m": round(distance, 1), "pct": 100.0}],
            "lead_in_geojson": None,
            "lead_out_geojson": None,
        },
        "edges": [
            {
                "seq": 0,
                "way_id": "12345",
                "road_name": "A96",
                "road_class": "primary",
                "length_m": round(distance, 1),
                "speed_limit_mph": limit_mph,
                "speed_limit_source": "posted",
                "avg_observed_mph": 28.0,
                "max_observed_mph": round(max_mph, 1),
                "begin_shape_idx": 0,
                "end_shape_idx": len(points) - 1,
            }
        ],
        "events": events,
        "points": matched,
    }
