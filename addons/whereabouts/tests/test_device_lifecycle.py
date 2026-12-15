"""Token rotation and safe device deletion on the Ingress-only UI listener."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select

from backend.models import Device, RawPoint, Trip
from backend.security import hash_token


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _batch(start_ts: int, count: int = 3) -> dict:
    features = []
    lat = 57.6480
    for i in range(count):
        if i >= 1:
            lat += 0.00025
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-3.3220, round(lat, 6)]},
                "properties": {
                    "timestamp": _iso(start_ts + i * 4),
                    "horizontal_accuracy": 8.0,
                    "speed": 0.0 if i == 0 else 8.0,
                    "motion": ["stationary"] if i == 0 else ["automotive"],
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


async def _create(client, name: str) -> dict:
    resp = await client["ui"].post("/api/devices", json={"name": name})
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    return resp.json()


async def _counts(client, device_id: int) -> tuple[int, int]:
    async with client["rt"].session_factory() as session:
        points = (
            await session.execute(
                select(func.count()).select_from(RawPoint).where(RawPoint.device_id == device_id)
            )
        ).scalar_one()
        trips = (
            await session.execute(
                select(func.count()).select_from(Trip).where(Trip.device_id == device_id)
            )
        ).scalar_one()
    return int(points), int(trips)


async def test_rotate_token_invalidates_old_and_preserves_history(client):
    dev = await _create(client, "Rotate")
    old_token = dev["token"]
    old_headers = {"Authorization": f"Bearer {old_token}"}
    start_ts = 1797287000
    resp = await client["ingest"].post("/ingest/overland", json=_batch(start_ts), headers=old_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["stored"] == 3

    async with client["rt"].session_factory() as session:
        device = await session.get(Device, dev["id"])
        device.ha_person_entity = "person.rotate"
        device.avatar_url = "/local/rotate.png"
        await session.commit()
        before_points, before_trips = await _counts(client, dev["id"])

    rotated = await client["ui"].post(f"/api/devices/{dev['id']}/rotate-token")
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers.get("cache-control") == "no-store"
    body = rotated.json()
    assert set(body) == {"id", "token"}
    assert body["id"] == dev["id"]
    assert body["token"] != old_token
    assert len(body["token"]) >= 40

    # The previous token stops working immediately, including on the exact old payload.
    old_resp = await client["ingest"].post(
        "/ingest/overland", json=_batch(start_ts, count=2), headers=old_headers
    )
    assert old_resp.status_code == 401
    new_headers = {"Authorization": f"Bearer {body['token']}"}
    new_resp = await client["ingest"].post(
        "/ingest/overland", json=_batch(start_ts + 100), headers=new_headers
    )
    assert new_resp.status_code == 200, new_resp.text
    assert new_resp.json()["stored"] == 3

    async with client["rt"].session_factory() as session:
        device = await session.get(Device, dev["id"])
        assert device.token_hash == hash_token(body["token"])
        assert device.token_hash != hash_token(old_token)
        assert device.ha_person_entity == "person.rotate"
        assert device.avatar_url == "/local/rotate.png"
        assert device.last_lat is not None
    after_points, after_trips = await _counts(client, dev["id"])
    assert after_points == before_points + 3
    assert after_trips >= before_trips
    live = (await client["ui"].get("/api/live")).json()
    assert "token" not in live["devices"][0]
    assert "token_hash" not in live["devices"][0]


async def test_rotate_unknown_device_is_404(client):
    resp = await client["ui"].post("/api/devices/999/rotate-token")
    assert resp.status_code == 404
    assert "token" not in resp.text.lower()


async def test_ingest_listener_has_no_rotate_or_delete_routes(client):
    dev = await _create(client, "NoRoutes")
    for method in ("post", "delete", "get"):
        for path in (f"/api/devices/{dev['id']}/rotate-token", f"/api/devices/{dev['id']}"):
            resp = await getattr(client["ingest"], method)(path)
            assert resp.status_code in (404, 405), (method, path, resp.status_code)


async def test_delete_unknown_device_is_404(client):
    resp = await client["ui"].delete("/api/devices/999")
    assert resp.status_code == 404


async def test_delete_unused_device_allows_recreation_without_old_token(client):
    dev = await _create(client, "Reuse")
    old_token = dev["token"]
    rt = client["rt"]
    # Simulate stale in-memory device state accumulated under this id, including a state
    # that must not leak to a replacement that SQLite may give the reused integer id.
    async with rt.session_factory() as session:
        device = await session.get(Device, dev["id"])
        stale = rt.state_for(device)
        stale.state = "MOVING"
        stale.last_valid_ts = 1797287000

    resp = await client["ui"].delete(f"/api/devices/{dev['id']}")
    assert resp.status_code == 204
    assert resp.content == b""
    assert dev["id"] not in rt.device_states
    assert (await client["ui"].get("/api/live")).json()["devices"] == []
    assert (await rt.build_snapshot())["devices"] == []

    old_headers = {"Authorization": f"Bearer {old_token}"}
    assert (
        await client["ingest"].post("/ingest/overland", json=_batch(1797287000), headers=old_headers)
    ).status_code == 401

    recreated = await _create(client, "Reuse")
    assert recreated["token"] != old_token
    assert recreated["id"] not in rt.device_states or (
        rt.device_states[recreated["id"]].state == "PARKED"
        and rt.device_states[recreated["id"]].last_valid_ts is None
    )
    assert (
        await client["ingest"].post("/ingest/overland", json=_batch(1797287000), headers=old_headers)
    ).status_code == 401
    new_headers = {"Authorization": f"Bearer {recreated['token']}"}
    ok = await client["ingest"].post(
        "/ingest/overland", json=_batch(1797287000, count=1), headers=new_headers
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["stored"] == 1
    assert ok.json()["trips_started"] == 0
    # The fresh device starts parked; it must not inherit the deleted device's MOVING state.
    async with rt.session_factory() as session:
        fresh = await session.get(Device, recreated["id"])
        assert fresh.state == "PARKED"
        assert fresh.last_seen_ts is not None
    fresh_state = rt.device_states[recreated["id"]]
    assert fresh_state.state == "PARKED"
    assert fresh_state.last_valid_ts == 1797287000


async def test_delete_blocked_by_raw_points_including_invalid(client):
    dev = await _create(client, "HasPoints")
    headers = {"Authorization": f"Bearer {dev['token']}"}
    # Accuracy > 50 m is stored as a rejected (invalid) point and must still block deletion.
    bad = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-3.3220, 57.6480]},
        "properties": {
            "timestamp": _iso(1797287000),
            "horizontal_accuracy": 200.0,
            "speed": 0.0,
            "motion": ["stationary"],
        },
    }
    resp = await client["ingest"].post("/ingest/overland", json=bad, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["valid"] == 0 and resp.json()["rejected"] == 1
    async with client["rt"].session_factory() as session:
        rows = (await session.execute(select(RawPoint))).scalars().all()
        assert len(rows) == 1 and rows[0].is_valid is False
    resp = await client["ui"].delete(f"/api/devices/{dev['id']}")
    assert resp.status_code == 409
    async with client["rt"].session_factory() as session:
        assert await session.get(Device, dev["id"]) is not None


async def test_delete_blocked_by_trip_history(client):
    dev = await _create(client, "HasTrip")
    async with client["rt"].session_factory() as session:
        session.add(Trip(device_id=dev["id"], status="completed", started_at=1797287000,
                         ended_at=1797287060))
        await session.commit()
    resp = await client["ui"].delete(f"/api/devices/{dev['id']}")
    assert resp.status_code == 409
    async with client["rt"].session_factory() as session:
        assert await session.get(Device, dev["id"]) is not None
        assert (await _counts(client, dev["id"]))[1] == 1


async def test_delete_blocked_by_active_state_or_last_seen_or_metadata(client):
    cases = [
        ("State", {"state": "MOVING"}),
        ("ActiveTrip", {"active_trip_id": 123}),
        ("LastSeen", {"last_seen_ts": 1797287000}),
        ("LastPos", {"last_lat": 57.648, "last_lon": -3.322}),
        ("Trail", {"trail_json": [[-3.322, 57.648]]}),
        ("Meta", {"ha_person_entity": "person.x"}),
    ]
    for name, fields in cases:
        dev = await _create(client, name)
        async with client["rt"].session_factory() as session:
            device = await session.get(Device, dev["id"])
            for key, value in fields.items():
                setattr(device, key, value)
            await session.commit()
        resp = await client["ui"].delete(f"/api/devices/{dev['id']}")
        assert resp.status_code == 409, (name, resp.status_code)
        async with client["rt"].session_factory() as session:
            assert await session.get(Device, dev["id"]) is not None, name


async def test_rotate_and_delete_responses_do_not_log_tokens(client, caplog):
    dev = await _create(client, "Secret")
    caplog.set_level(logging.DEBUG, logger="whereabouts")
    caplog.set_level(logging.INFO)
    rotated = await client["ui"].post(f"/api/devices/{dev['id']}/rotate-token")
    assert rotated.status_code == 200
    token = rotated.json()["token"]
    deleted = await client["ui"].delete(f"/api/devices/{dev['id']}")
    assert deleted.status_code == 204
    conflict = await client["ui"].delete(f"/api/devices/{dev['id']}")
    assert conflict.status_code == 404
    for record in caplog.records:
        if record.name.startswith("aiosqlite"):
            continue
        text = record.getMessage()
        assert dev["token"] not in text
        assert token not in text
        assert hash_token(dev["token"]) not in text
        assert hash_token(token) not in text
    assert token not in conflict.text


async def test_inflight_ingest_cannot_write_under_rotated_deleted_or_reused_identity(client):
    from backend.models import Device
    from backend.pipeline import ingest_points

    rt = client["rt"]
    dev = await _create(client, "Racer")
    async with rt.session_factory() as session:
        stale_view = await session.get(Device, dev["id"])
        stale_hash = stale_view.token_hash

    rotated = (await client["ui"].post(f"/api/devices/{dev['id']}/rotate-token")).json()
    # The ingest handler authenticated this object before the rotation committed; the
    # pipeline must re-check under the lock and refuse to write.
    point = {
        "ts_utc": 1797287000, "lat": 57.648, "lon": -3.322,
        "accuracy_m": 8.0, "speed_mps": 0.0, "bearing_deg": None,
        "altitude_m": None, "activity": "stationary", "battery_pct": None,
        "is_charging": None,
    }
    result = await ingest_points(rt, stale_view, [dict(point)])
    assert result["stored"] == 0
    assert await _counts(client, dev["id"]) == (0, 0)
    assert stale_view.token_hash == stale_hash

    # Delete an unused device, recreate it (possibly reusing the same integer id), then
    # present the old in-memory view to the pipeline: it must not write to the new device.
    other = await _create(client, "Replaced")
    async with rt.session_factory() as session:
        old_view = await session.get(Device, other["id"])
    assert (await client["ui"].delete(f"/api/devices/{other['id']}")).status_code == 204
    fresh = await _create(client, "Replaced")
    stale_result = await ingest_points(rt, old_view, [dict(point)])
    assert stale_result["stored"] == 0
    assert await _counts(client, fresh["id"]) == (0, 0)
    assert (await client["ui"].get("/api/live")).json()["devices"][0]["last_seen_ts"] is None
    assert fresh["token"] != rotated["token"]
