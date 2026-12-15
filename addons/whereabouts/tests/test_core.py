from __future__ import annotations

import json

import pytest

from backend.geo import decode_polyline6, encode_polyline6
from backend.parsers import parse_overland, parse_owntracks
from backend.prefilter import dedupe_points, evaluate_point
from backend.security import generate_token, hash_token, tokens_match
from backend.state_machine import (
    DWELL_PENDING,
    FINALISING,
    MOVING,
    PARKED,
    DeviceState,
    step,
)

BASE_TS = 1797287000


def test_polyline6_roundtrip():
    coords = [[57.648, -3.321], [57.6485, -3.3205], [57.649, -3.319]]
    decoded = decode_polyline6(encode_polyline6(coords))
    assert len(decoded) == 3
    assert decoded[1] == pytest.approx(coords[1], abs=1e-6)


def test_token_hash_constant_time_check():
    token = generate_token()
    assert len(token) >= 40
    assert tokens_match(token, hash_token(token))
    assert not tokens_match(token + "x", hash_token(token))


def test_parse_overland_feature_collection():
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-3.321, 57.648]},
                "properties": {
                    "timestamp": "2026-12-14T10:00:00Z",
                    "horizontal_accuracy": 8.5,
                    "speed": 12.0,
                    "course": 91.0,
                    "motion": ["automotive"],
                    "battery_level": 0.71,
                    "battery_state": "charging",
                },
            }
        ],
    }
    points = parse_overland(payload)
    assert len(points) == 1
    p = points[0]
    assert p["lat"] == pytest.approx(57.648)
    assert p["lon"] == pytest.approx(-3.321)
    assert p["ts_utc"] == 1797242400
    assert p["speed_mps"] == 12.0
    assert p["activity"] == "automotive"
    assert p["battery_pct"] == 71.0
    assert p["is_charging"] is True


def test_parse_owntracks_kmh_to_mps():
    points = parse_owntracks({"lat": 57.6, "lon": -3.3, "tst": BASE_TS, "vel": 36, "batt": 88, "acc": 12})
    assert len(points) == 1
    assert points[0]["speed_mps"] == pytest.approx(10.0)
    assert points[0]["battery_pct"] == 88.0


def test_accuracy_gate_and_dedupe():
    bad = {"ts_utc": BASE_TS, "lat": 57.0, "lon": -3.0, "accuracy_m": 120.0, "speed_mps": 0.0}
    ok = {"ts_utc": BASE_TS + 3, "lat": 57.0, "lon": -3.0, "accuracy_m": 10.0, "speed_mps": 0.0}
    assert evaluate_point(bad, [], PARKED)[1] == "accuracy"
    assert evaluate_point(ok, [{"ts_utc": BASE_TS, "lat": 57.0, "lon": -3.0}], PARKED)[0]
    out = dedupe_points([{"ts_utc": 5, "lat": 1, "lon": 1}, {"ts_utc": 1, "lat": 0, "lon": 0}])
    assert [p["ts_utc"] for p in out] == [1, 5]


def test_teleport_guard():
    prev = [{"ts_utc": BASE_TS, "lat": 57.0, "lon": -3.0}]
    jump = {"ts_utc": BASE_TS + 3, "lat": 58.0, "lon": -3.0, "accuracy_m": 5.0, "speed_mps": 0.0}
    assert evaluate_point(jump, prev, MOVING)[1] == "teleport"


def test_state_machine_lifecycle():
    ds = DeviceState(device_id=1)
    ts = BASE_TS
    # Parked anchors around Home.
    for i in range(4):
        step(ds, {"ts_utc": ts + i, "lat": 57.6480, "lon": -3.3220, "speed_mps": 0.0}, zones=[])
    assert ds.state == PARKED
    # Drive off: > 80 m displacement + speed.
    tr = step(ds, {"ts_utc": ts + 10, "lat": 57.6495, "lon": -3.3220, "speed_mps": 8.0}, zones=[])
    assert tr and tr[0].kind == "trip_started"
    assert ds.state == MOVING
    ds.active_trip_id = 42
    # Drive normally; last moving point is at ts+20.
    tr = step(ds, {"ts_utc": ts + 20, "lat": 57.6510, "lon": -3.3210, "speed_mps": 9.0}, zones=[])
    assert tr == []
    assert ds.last_moving_ts == ts + 20
    # Slow to a halt; 46 s of slow speed trips MOVING -> DWELL_PENDING with no transition.
    tr = step(ds, {"ts_utc": ts + 25, "lat": 57.6512, "lon": -3.3209, "speed_mps": 0.1}, zones=[])
    assert ds.state == MOVING and tr == []
    tr = step(ds, {"ts_utc": ts + 71, "lat": 57.6512, "lon": -3.3209, "speed_mps": 0.0}, zones=[])
    assert ds.state == DWELL_PENDING and tr == []
    # Stationary beyond trip_dwell_seconds -> FINALISING, ended_at trimmed to last moving fix
    # (ts-relative dwell is measured from the first slow fix at ts+25).
    tr = step(ds, {"ts_utc": ts + 25 + 180, "lat": 57.6512, "lon": -3.3209, "speed_mps": 0.0}, zones=[])
    assert ds.state == FINALISING
    assert tr and tr[0].kind == "trip_finalising"
    assert tr[0].extra["ended_at"] == ts + 20


def test_state_machine_resume_from_dwell():
    ds = DeviceState(device_id=2, state=DWELL_PENDING, active_trip_id=7)
    ds.anchor_lat, ds.anchor_lon = 57.65, -3.32
    ds.slow_since = BASE_TS
    tr = step(ds, {"ts_utc": BASE_TS + 10, "lat": 57.6510, "lon": -3.32, "speed_mps": 6.0}, zones=[])
    assert ds.state == MOVING
    assert tr and tr[0].kind == "trip_resumed"


def test_zone_dwell_uses_shorter_timeout():
    ds = DeviceState(device_id=3, state=DWELL_PENDING, active_trip_id=9)
    ds.anchor_lat, ds.anchor_lon = 57.648, -3.322
    ds.slow_since = BASE_TS
    zone = {"name": "Home", "lat": 57.648, "lon": -3.322, "radius_m": 100}
    tr = step(
        ds,
        {"ts_utc": BASE_TS + 91, "lat": 57.648, "lon": -3.322, "speed_mps": 0.0},
        trip_dwell_seconds=180,
        zone_dwell_seconds=90,
        zones=[zone],
    )
    assert tr and tr[0].kind == "trip_finalising"
