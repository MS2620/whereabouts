"""Regression tests for backend contracts exercised through the real HA/ingest/worker paths.

Each test pins a bug that was demonstrated before the fix:

* HA zone fetch must signal an outage distinctly from "no zones" (never wipe places).
* One far-future fix must not freeze the trip state machine.
* The live match window must follow the newest fixes, not the oldest in the trip.
* A delayed offline batch must not rewind the device's live position/place.
* A failed trip match must release the device back to PARKED.
* The 8099 UI listener must only accept HA Ingress (the Supervisor), never direct LAN or
  a neighbouring container on the internal network.
* ``units: list(imperial|metric)`` options must be normalised to a single unit.
"""
from __future__ import annotations

import importlib
import json

import httpx

from backend.config import load_options
from backend.models import Device, RawPoint, Trip
from backend.security import hash_token
from backend.worker import process_trip

START = 1797287000


def _point(ts: int, lat: float, lon: float, speed: float = 0.0, activity: str = "stationary",
           accuracy: float = 6.0) -> dict:
    return {
        "ts_utc": ts,
        "lat": lat,
        "lon": lon,
        "accuracy_m": accuracy,
        "speed_mps": speed,
        "bearing_deg": 0.0,
        "altitude_m": 0.0,
        "activity": activity,
        "battery_pct": 80.0,
        "is_charging": False,
    }


async def _device(rt, name="P"):
    async with rt.session_factory() as session:
        device = Device(name=name, token_hash=hash_token("t"), state="PARKED")
        session.add(device)
        await session.commit()
        await session.refresh(device)
        return device.id


async def _load(rt, model, pk):
    async with rt.session_factory() as session:
        return await session.get(model, pk)


def test_units_list_option_is_normalised(tmp_path):
    options_file = tmp_path / "options.json"
    options_file.write_text(json.dumps({"units": ["metric"]}), encoding="utf-8")
    assert load_options(str(options_file)).units == "metric"
    options_file.write_text(json.dumps({"units": ["bogus"]}), encoding="utf-8")
    assert load_options(str(options_file)).units == "imperial"
    options_file.write_text(json.dumps({"units": "imperial"}), encoding="utf-8")
    assert load_options(str(options_file)).units == "imperial"


async def test_ha_zone_outage_is_distinct_from_empty(monkeypatch):
    module = importlib.import_module("backend.ha")

    class Down(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectError("down", request=request)

    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = Down()
        return original(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", patched)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    assert await module.fetch_zones() is None


async def test_future_fix_does_not_freeze_state_machine(runtime):
    from backend.pipeline import ingest_points

    device_id = await _device(runtime)
    # A phone clock far in the future must be rejected, not advance last_valid_ts.
    await ingest_points(runtime, await _load(runtime, Device, device_id),
                        [_point(4102444800, 57.648, -3.322)])
    assert runtime.device_states[device_id].last_valid_ts is None

    drive = [_point(START + i * 4, 57.648 + i * 0.0004, -3.322, speed=12.0,
                    activity="automotive") for i in range(20)]
    result = await ingest_points(runtime, await _load(runtime, Device, device_id), drive)
    assert result["trips_started"] == 1
    assert runtime.device_states[device_id].state == "MOVING"


async def test_live_trail_follows_newest_fixes(runtime):
    from backend.pipeline import ingest_points

    device_id = await _device(runtime)
    parked = [_point(START + i * 4, 57.6480, -3.3220) for i in range(8)]
    await ingest_points(runtime, await _load(runtime, Device, device_id), parked)

    lat = 57.6480
    moving = []
    for i in range(40):  # more than the 20-point live window
        lat += 0.00025
        moving.append(_point(START + (8 + i) * 4, round(lat, 6), -3.3220,
                             speed=12.0, activity="automotive"))
    await ingest_points(runtime, await _load(runtime, Device, device_id), moving)

    device = await _load(runtime, Device, device_id)
    assert device.trail_json
    assert abs(device.trail_json[-1][1] - round(lat, 6)) < 0.0005


async def test_delayed_batch_does_not_rewind_device(runtime):
    from backend.pipeline import ingest_points

    device_id = await _device(runtime)
    await ingest_points(runtime, await _load(runtime, Device, device_id),
                        [_point(START + i, 57.66, -3.30) for i in range(3)])
    # A delayed offline batch from an earlier time and different place must be archived
    # but never drag the live view back to it.
    await ingest_points(runtime, await _load(runtime, Device, device_id),
                        [_point(START - 1200 + i, 57.648, -3.322) for i in range(3)])

    device = await _load(runtime, Device, device_id)
    assert abs(device.last_lat - 57.66) < 1e-6
    assert device.last_place_name == "Work"


async def test_match_failure_releases_device(runtime):
    async with runtime.session_factory() as session:
        device = Device(name="Fail", token_hash=hash_token("f"), state="FINALISING")
        session.add(device)
        await session.commit()
        await session.refresh(device)
        trip = Trip(device_id=device.id, status="finalising", started_at=START, ended_at=START + 60)
        session.add(trip)
        await session.commit()
        await session.refresh(trip)
        device.active_trip_id = trip.id
        for i in range(5):
            session.add(RawPoint(device_id=device.id, ts_utc=START + i * 4, lat=57.0 + i * 1e-4,
                                 lon=-3.0, is_valid=True, trip_id=trip.id, speed_mps=8.0))
        await session.commit()
        trip_id, device_id = trip.id, device.id

    async def boom(*_a, **_k):
        raise RuntimeError("valhalla down")

    original = runtime.matching.match_trip
    runtime.matching.match_trip = boom
    try:
        assert await process_trip(runtime, trip_id) is None
    finally:
        runtime.matching.match_trip = original

    assert (await _load(runtime, Trip, trip_id)).status == "match_failed"
    device = await _load(runtime, Device, device_id)
    assert device.state == "PARKED"
    assert device.active_trip_id is None


async def test_ui_listener_only_accepts_ingress_source(runtime):
    from backend.ui_api import create_ui_app

    app = create_ui_app(runtime)

    async def status_for(ip: str, method: str = "get", path: str = "/api/live"):
        transport = httpx.ASGITransport(app=app, client=(ip, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://ui") as client:
            if method == "post":
                return (await client.post(path, json={"name": f"dev-{ip}"})).status_code
            return (await client.get(path)).status_code

    assert await status_for("172.30.32.2") == 200
    assert await status_for("10.0.0.99") == 403
    assert await status_for("172.30.32.5") == 403
    assert await status_for("10.0.0.99", method="post", path="/api/devices") == 403


async def test_trips_date_uses_real_uk_midnight_across_dst(runtime):
    from datetime import datetime

    from backend.models import Trip
    from backend.store import UK_TZ, list_trips_for_date

    device_id = await _device(runtime, name="Dst")
    # 00:30 UK on 26 Oct 2026 (the day after the clocks go back) must not appear under the
    # 25th, which is a 25-hour local day.
    local = datetime(2026, 10, 26, 0, 30, tzinfo=UK_TZ)
    async with runtime.session_factory() as session:
        session.add(
            Trip(
                device_id=device_id,
                status="completed",
                started_at=int(local.timestamp()),
                ended_at=int(local.timestamp()) + 600,
            )
        )
        await session.commit()
        assert await list_trips_for_date(session, device_id, "2026-10-25") == []
        assert len(await list_trips_for_date(session, device_id, "2026-10-26")) == 1


async def test_trip_detail_points_are_trimmed_to_trip_window(runtime):
    """The trip detail must not plot parked fixes stored after the trip was end-trimmed.

    Fixes arriving while the device is FINALISING still get the trip_id stamped on them
    even though the matcher trims them away (``trip.ended_at`` is the last moving fix).
    Returning them made the Speed-vs-limit chart span the whole dwell. In-progress trips
    have no ``ended_at`` yet and must still return every fix recorded so far.
    """
    from backend.store import trip_points
    from backend.ui_api import _trip_detail_payload

    device_id = await _device(runtime, name="Window")
    async with runtime.session_factory() as session:
        done = Trip(device_id=device_id, status="completed", started_at=START,
                    ended_at=START + 15)
        active = Trip(device_id=device_id, status="active", started_at=START, ended_at=None)
        session.add_all([done, active])
        await session.commit()
        await session.refresh(done)
        await session.refresh(active)
        for i in range(4):  # in-window fixes for the finished trip
            session.add(RawPoint(device_id=device_id, ts_utc=START + i * 5, lat=57.0,
                                 lon=-3.0, is_valid=True, trip_id=done.id, speed_mps=10.0))
        session.add(RawPoint(device_id=device_id, ts_utc=START + 300, lat=57.0, lon=-3.0,
                             is_valid=True, trip_id=done.id, speed_mps=0.0))
        for i in range(3):  # in-progress trip keeps everything recorded so far
            session.add(RawPoint(device_id=device_id, ts_utc=START + 1000 + i * 5, lat=57.0,
                                 lon=-3.0, is_valid=True, trip_id=active.id, speed_mps=10.0))
        await session.commit()
        done_points = await trip_points(session, done.id)
        active_points = await trip_points(session, active.id)

    finished = _trip_detail_payload(done, [], [], done_points)
    assert [p["ts_utc"] for p in finished["points"]] == [START, START + 5, START + 10, START + 15]
    running = _trip_detail_payload(active, [], [], active_points)
    assert [p["ts_utc"] for p in running["points"]] == [
        START + 1000, START + 1005, START + 1010
    ]
