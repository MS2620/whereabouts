from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.geo import haversine_m

UK = ZoneInfo("Europe/London")


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drive_batch(start_ts: int, count: int = 40, step_s: int = 4):
    """A short synthetic drive north from Home (approximately 15 mph)."""
    features = []
    lat = 57.6480
    for i in range(count):
        if i < 8:
            # Parked at the driveway (starburst suppression applies).
            pass
        elif i < 14:
            lat += 0.00012  # accelerate out
        elif i < 24:
            lat += 0.00030  # ~30 mph
        else:
            lat += 0.00025
        # 16 m/s (~36 mph) in the last stretch: above the fake 30 mph limit + tolerance,
        # so the matcher emits a speeding event.
        speed = 0.0 if i < 8 else (16.0 if i >= 24 else 8.0)
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-3.3220, round(lat, 6)]},
                "properties": {
                    "timestamp": _iso(start_ts + i * step_s),
                    "horizontal_accuracy": 8.0,
                    "speed": speed,
                    "course": 0.0,
                    "motion": ["automotive"] if i >= 8 else ["stationary"],
                    "battery_level": 0.8,
                    "battery_state": "unplugged",
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


async def _create_device(client, name="Mauro"):
    resp = await client["ui"].post("/api/devices", json={"name": name})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"id", "token"}
    return body


async def test_device_creation_returns_token_once(client):
    first = await _create_device(client, "Mauro")
    assert isinstance(first["id"], int)
    assert len(first["token"]) >= 40
    dup = await client["ui"].post("/api/devices", json={"name": "Mauro"})
    assert dup.status_code == 409
    # Token is never exposed by the live snapshot.
    live = (await client["ui"].get("/api/live")).json()
    assert "token" not in live["devices"][0]
    assert "token_hash" not in live["devices"][0]
    assert live["units"] == "imperial"
    assert {p["name"] for p in live["places"]} == {"Home", "Work"}


async def test_ingest_requires_bearer(client):
    dev = await _create_device(client)
    resp = await client["ingest"].post("/ingest/overland", json=_drive_batch(1797287000))
    assert resp.status_code == 401
    resp = await client["ingest"].post(
        "/ingest/overland",
        json=_drive_batch(1797287000),
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert resp.status_code == 401
    health = await client["ingest"].get("/health")
    assert health.status_code == 200
    # No UI routes leak onto the ingestion listener.
    assert (await client["ingest"].get("/api/live")).status_code == 404


async def test_ingest_listener_only_exposes_ingest_paths(client):
    dev = await _create_device(client)
    for path in ("/api/trips", "/gb.pmtiles", "/ws", "/"):
        resp = await client["ingest"].get(path)
        assert resp.status_code in (404, 405), path


async def test_ui_listener_has_no_ingest_routes(client):
    dev = await _create_device(client)
    for method in ("get", "post"):
        resp = await getattr(client["ui"], method)("/ingest/overland")
        assert resp.status_code == 404, (method, resp.status_code)


async def test_synthetic_drive_creates_and_finalises_trip(client):
    dev = await _create_device(client)
    headers = {"Authorization": f"Bearer {dev['token']}"}
    start_ts = 1797287000  # 2026-12-14 ~10:03 UTC
    batch = _drive_batch(start_ts)
    resp = await client["ingest"].post("/ingest/overland", json=batch, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stored"] == 40
    assert body["trips_started"] == 1

    # Duplicate delivery is idempotent on (device_id, ts_utc).
    resp2 = await client["ingest"].post("/ingest/overland", json=batch, headers=headers)
    assert resp2.json()["stored"] == 0

    # Live snapshot has a snapping trail and a speed limit from live_match.
    live = (await client["ui"].get("/api/live")).json()
    device = live["devices"][0]
    assert device["state"] == "MOVING"
    assert device["speed_limit_mph"] == 60
    assert device["trail"]
    assert device["last_lat"] > 57.6480

    # Finish: stationary batch inside Home for > 90 s (zone dwell timeout).
    last_ts = start_ts + 39 * 4
    finish_features = []
    lat = 57.6480 + (39 * 0.00025)
    for i in range(1, 40):
        finish_features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-3.3220, round(lat, 6)]},
                "properties": {
                    "timestamp": _iso(last_ts + i * 5),
                    "horizontal_accuracy": 6.0,
                    "speed": 0.0,
                    "motion": ["stationary"],
                    "battery_level": 0.7,
                },
            }
        )
    resp = await client["ingest"].post(
        "/ingest/overland", json={"type": "FeatureCollection", "features": finish_features}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["trips_finished"] == 1

    # Drain the finalisation worker queue manually (real app runs worker_loop).
    from backend.worker import process_trip

    job = await asyncio.wait_for(client["rt"].trip_queue.get(), timeout=1)
    await process_trip(client["rt"], job["trip_id"], rematch=job.get("rematch", False))
    client["rt"].trip_queue.task_done()

    uk_date = datetime.fromtimestamp(start_ts, tz=UK).strftime("%Y-%m-%d")
    trips = (await client["ui"].get(f"/api/trips?device_id={dev['id']}&date={uk_date}")).json()
    assert len(trips) == 1
    trip = trips[0]
    assert trip["status"] == "completed"
    assert trip["road_distance_m"] > 100
    assert trip["max_speed_mph"] > 25
    assert trip["ended_at"] < last_ts + 40 * 5  # end trimming drops parked minutes

    detail = (await client["ui"].get(f"/api/trips/{trip['id']}")).json()
    assert detail["trip"]["matched_polyline6"]
    assert detail["edges"][0]["road_name"] == "A96"
    assert detail["edges"][0]["speed_limit_source"] == "posted"
    assert detail["points"] and all("speed_limit_mph" in p for p in detail["points"])
    assert any(p["speed_limit_mph"] == 30 for p in detail["points"])
    # The detail payload must only span the trip itself. Parked tail fixes stored while the
    # trip was FINALISING still carry trip_id, and returning them made the chart plot minutes
    # of stationary time after a 27 s trip.
    assert max(p["ts_utc"] for p in detail["points"]) <= trip["ended_at"]
    assert min(p["ts_utc"] for p in detail["points"]) >= trip["started_at"]
    assert detail["events"], "speeding events expected from the 30 mph fake limit"
    assert detail["trip"]["speeding_event_count"] == len(
        [e for e in detail["events"] if e["event_type"] == "speeding"]
    )

    # Re-match is idempotent and refreshes edges/events.
    resp = await client["ui"].post(f"/api/trips/{trip['id']}/rematch")
    assert resp.status_code == 200, resp.text
    rematched = resp.json()
    assert rematched["trip"]["road_distance_m"] == pytest.approx(trip["road_distance_m"], abs=1.0)
    assert len(rematched["edges"]) == 1

    # Device returned to PARKED, HA events fired, the trip ended event carries the trip.
    live = (await client["ui"].get("/api/live")).json()
    assert live["devices"][0]["state"] == "PARKED"
    from tests.fakes import fakeha

    names = [e["name"] for e in fakeha.calls["events"]]
    assert "whereabouts_trip_started" in names
    assert "whereabouts_trip_ended" in names
    ended = [e for e in fakeha.calls["events"] if e["name"] == "whereabouts_trip_ended"][-1]
    assert ended["data"]["trip_id"] == trip["id"]
    assert fakeha.calls["published"], "publish_device must be called on transitions"
    # Secrets never leave via HA publishes.
    for pub in fakeha.calls["published"]:
        assert "token" not in pub["device"] and "token_hash" not in pub["device"]


async def test_offline_out_of_order_batch(client):
    dev = await _create_device(client)
    headers = {"Authorization": f"Bearer {dev['token']}"}
    # A past timestamp: this exercises out-of-order replay, not a future device clock
    # (which the pre-filter rejects separately).
    start_ts = 1797280000
    batch = _drive_batch(start_ts, count=30)
    batch["features"] = list(reversed(batch["features"]))  # rural dead-zone flush
    resp = await client["ingest"].post("/ingest/overland", json=batch, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["trips_started"] == 1


async def test_pmtiles_range_requests(client):
    full = await client["ui"].get("/gb.pmtiles")
    assert full.status_code == 200
    assert full.headers["accept-ranges"] == "bytes"
    assert len(full.content) == 256 * 64

    part = await client["ui"].get("/gb.pmtiles", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206
    assert part.headers["content-range"] == f"bytes 0-99/{256*64}"
    assert len(part.content) == 100

    tail = await client["ui"].get("/gb.pmtiles", headers={"Range": "bytes=16300-"})
    assert tail.status_code == 206
    assert len(tail.content) == 256 * 64 - 16300

    bad = await client["ui"].get("/gb.pmtiles", headers={"Range": f"bytes={256*64}-"})
    assert bad.status_code == 416


async def test_trips_date_validation(client):
    dev = await _create_device(client)
    assert (await client["ui"].get("/api/trips?device_id=1&date=14-12-2026")).status_code == 400
    assert (await client["ui"].get("/api/trips?device_id=999")).status_code == 404


async def test_websocket_full_snapshot(client):
    from starlette.testclient import TestClient

    from backend.runtime import Runtime
    from backend.ui_api import create_ui_app

    dev = await _create_device(client)
    app = create_ui_app(client["rt"])
    # The UI listener only accepts HA Ingress (Supervisor 172.30.32.2); mimic that source.
    with TestClient(app, client=("172.30.32.2", 50000)) as tc:
        with tc.websocket_connect("/ws") as ws:
            payload = ws.receive_json()
            assert set(payload) == {"devices", "places", "units", "map_config"}
            assert payload["devices"][0]["name"] == "Mauro"
            assert "trail" in payload["devices"][0]
