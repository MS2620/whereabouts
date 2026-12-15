"""Contract test against the real backend.matching module (peer-owned).

Skips while the module is still being written. Once `live_match`/`match_trip` exist it
drives them through the documented `http_transport` option with a stubbed Valhalla, so the
pipeline/worker/store hand-off is exercised against the production matcher, not a fake.
"""
from __future__ import annotations

import importlib

import httpx
import pytest

from backend.geo import encode_polyline6
from backend.runtime import Runtime


def _module():
    module = importlib.import_module("backend.matching")
    if not (hasattr(module, "live_match") and hasattr(module, "match_trip")):
        pytest.skip("backend.matching public functions not written yet")
    return module


def _trace_response(points):
    """A straight northbound 1 km road; every point matches the same single edge.

    ``distance_along_edge`` progresses from the start of the edge to just short of its
    end, as Valhalla reports for a partially traversed edge — that fraction is what the
    road-distance trim formula consumes.
    """
    from backend.geo import KMH_TO_MPH, haversine_m

    shape = [[p["lat"], p["lon"]] for p in points]
    edge_length_m = 1000.0
    total_m = sum(
        haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(shape, shape[1:])
    ) or 1.0
    edge_length_km = round(total_m / 1000.0, 4)
    matched = []
    travelled = 0.0
    for index, p in enumerate(points):
        if index:
            travelled += haversine_m(
                points[index - 1]["lat"], points[index - 1]["lon"], p["lat"], p["lon"]
            )
        matched.append(
            {
                "point": {"lat": p["lat"], "lon": p["lon"]},
                "edge_index": 0,
                "distance_along_edge": round(min(travelled / edge_length_m, 0.999), 4),
                "type": "matched",
            }
        )
    return {
        "shape": encode_polyline6(shape),
        "edges": [
            {
                "names": ["A96"],
                "length": edge_length_km,
                "speed_limit": 48,  # 48 km/h -> standardised to 30 mph
                "speed": 56,
                "road_class": "primary",
                "way_id": 12345,
                "begin_shape_index": 0,
                "end_shape_index": max(0, len(shape) - 1),
            }
        ],
        "matched_points": matched,
    }


def _transport():
    class Stub(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            import json

            payload = json.loads(request.content.decode())
            points = payload.get("shape") or []
            return httpx.Response(200, json=_trace_response(points))

    return Stub()


def _options():
    options = dict(Runtime.MATCH_DEFAULTS)
    options.update(
        {"valhalla_url": "http://valhalla.test", "http_transport": _transport()}
    )
    return options


def _points(n=30, start=1797287000):
    return [
        {
            "ts_utc": start + i * 4,
            "lat": 57.648 + i * 0.0002,
            "lon": -3.322,
            "accuracy_m": 6.0,
            "speed_mps": 9.0 + (i % 5),
            "bearing_deg": 0.0,
            "activity": "automotive",
        }
        for i in range(n)
    ]


async def test_live_match_real_module():
    module = _module()
    updates = await module.live_match(_points(18), _options())
    assert isinstance(updates, dict)
    assert "speed_limit_mph" in updates
    assert updates["speed_limit_mph"] == 30
    trail = updates.get("trail")
    assert isinstance(trail, list) and trail
    lon, lat = trail[-1]
    assert abs(lon - (-3.322)) < 0.01 and abs(lat - 57.648) < 0.01


async def test_match_trip_real_module():
    module = _module()
    points = _points(40)
    result = await module.match_trip(points, _options())
    assert set(result) >= {"trip", "edges", "events", "points"}
    assert result["edges"] and result["edges"][0]["road_name"] == "A96"
    assert result["points"] and all("speed_limit_mph" in p for p in result["points"])
    trip = result["trip"]
    assert trip.get("road_distance_m", 0) > 0
    assert "matched_polyline6" in trip
