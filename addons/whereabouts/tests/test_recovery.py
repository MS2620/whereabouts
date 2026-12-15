from __future__ import annotations

import asyncio

from backend.models import Device, RawPoint, Trip
from backend.recovery import recover_trips
from backend.security import hash_token


async def test_recovery_requeues_finalising_and_stale_active(runtime):
    async with runtime.session_factory() as session:
        device = Device(name="Rec", token_hash=hash_token("t"), state="FINALISING")
        session.add(device)
        await session.commit()
        await session.refresh(device)

        finalising = Trip(
            device_id=device.id, status="finalising", started_at=runtime.now_ts() - 600
        )
        stale = Trip(device_id=device.id, status="active", started_at=runtime.now_ts() - 7 * 3600)
        session.add_all([finalising, stale])
        await session.commit()
        await session.refresh(finalising)
        await session.refresh(stale)
        now = runtime.now_ts()
        session.add_all(
            [
                RawPoint(device_id=device.id, ts_utc=now - 500, lat=57.0, lon=-3.0, trip_id=finalising.id, is_valid=True),
                RawPoint(device_id=device.id, ts_utc=now - 7 * 3600 + 60, lat=57.0, lon=-3.0, trip_id=stale.id, is_valid=True),
            ]
        )
        device.active_trip_id = stale.id
        await session.commit()
        finalising_id, stale_id = finalising.id, stale.id

    result = await recover_trips(runtime)
    assert result == {"requeued": 1, "stale_finalised": 1}

    queued = set()
    while not runtime.trip_queue.empty():
        queued.add((await runtime.trip_queue.get())["trip_id"])
        runtime.trip_queue.task_done()
    assert queued == {finalising_id, stale_id}

    async with runtime.session_factory() as session:
        stale_trip = await session.get(Trip, stale_id)
        device = await session.get(Device, stale_trip.device_id)
        assert stale_trip.status == "finalising"
        assert stale_trip.ended_at is not None
        assert device.active_trip_id is None
        assert device.state == "PARKED"
