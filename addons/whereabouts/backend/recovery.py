"""Startup recovery: re-queue trips stranded by a restart and close stale active ones."""
from __future__ import annotations

import logging

from sqlalchemy import select

from .models import Device, RawPoint, Trip
from .runtime import Runtime

log = logging.getLogger("whereabouts.recovery")

# An active trip whose device has said nothing for this long is assumed abandoned
# (app killed, phone lost) and is finalised from the points already stored.
STALE_ACTIVE_S = 6 * 3600


async def recover_trips(rt: Runtime) -> dict[str, int]:
    """Requeue finalising trips; finalise stale active trips. Returns counts."""
    requeued = stale = 0
    async with rt.session_factory() as session:
        rows = await session.execute(
            select(Trip).where(Trip.status.in_(("active", "finalising")))
        )
        trips = list(rows.scalars())
        for trip in trips:
            last_ts = (
                await session.execute(
                    select(RawPoint.ts_utc)
                    .where(RawPoint.trip_id == trip.id)
                    .order_by(RawPoint.ts_utc.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if trip.status == "finalising":
                requeued += 1
                await rt.trip_queue.put({"trip_id": trip.id, "rematch": False})
                continue
            newest = max(filter(None, [last_ts, trip.started_at, trip.ended_at]), default=None)
            if newest is None:
                continue
            if (rt.now_ts() - int(newest)) > STALE_ACTIVE_S:
                trip.status = "finalising"
                if trip.ended_at is None:
                    trip.ended_at = int(last_ts or trip.started_at)
                device = await session.get(Device, trip.device_id)
                if device is not None and device.active_trip_id == trip.id:
                    device.active_trip_id = None
                    device.state = "PARKED"
                rt.device_states.pop(trip.device_id, None)
                stale += 1
                await rt.trip_queue.put({"trip_id": trip.id, "rematch": False})
        await session.commit()
    if requeued or stale:
        log.info("startup recovery: %s finalising trips requeued, %s stale trips finalised", requeued, stale)
    return {"requeued": requeued, "stale_finalised": stale}
