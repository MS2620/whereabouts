"""Async finalisation worker: runs full-trip Valhalla matching and commits UK metrics."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select

from .geo import haversine_m
from .matching import build_raw_trip_result
from .models import Device, RawPoint, Trip
from .runtime import Runtime
from .state_machine import PARKED
from .store import (
    apply_trip_updates,
    live_devices,
    replace_trip_edges,
    replace_trip_events,
    trip_dict,
    trip_points,
)
from .travel_mode import match_options

log = logging.getLogger("whereabouts.worker")

MAX_MATCH_POINTS = 6000


def _point_for_match(row: RawPoint, speed_limit_mph: float | None = None) -> dict[str, Any]:
    return {
        "ts_utc": int(row.ts_utc),
        "lat": float(row.lat),
        "lon": float(row.lon),
        "accuracy_m": row.accuracy_m,
        "speed_mps": row.speed_mps,
        "bearing_deg": row.bearing_deg,
        "altitude_m": row.altitude_m,
        "activity": row.activity,
    }


MOVING_SPEED_MPS = 0.45  # 1 mph: below this a fix counts as stopped


def _zone_name_at(rt: Runtime, lat: float, lon: float) -> str | None:
    """Name of the first HA zone containing the coordinate (nearest wins on overlap)."""
    best: tuple[float, str] | None = None
    for zone in rt.zones:
        zlat, zlon = zone.get("lat"), zone.get("lon")
        name = zone.get("name")
        if zlat is None or zlon is None or not name:
            continue
        distance = haversine_m(float(zlat), float(zlon), lat, lon)
        if distance <= float(zone.get("radius_m") or 100.0):
            if best is None or distance < best[0]:
                best = (distance, str(name))
    return best[1] if best else None


def trim_to_movement(
    points: list[dict[str, Any]], ended_at: int | None
) -> list[dict[str, Any]]:
    """End trimming (plan p9): drop the parked tail after the last moving fix.

    ``trip.ended_at`` is stamped on FINALISING with the last moving timestamp, so anything
    after it is the dwell that triggered finalisation. Feeding those parked minutes to the
    matcher would inflate ``total_duration_s`` and drag ``avg_moving_mph`` down.
    """
    if ended_at is None:
        return points
    trimmed = [p for p in points if int(p["ts_utc"]) <= int(ended_at)]
    # Drop only the trailing stopped run; interior traffic-light stops are real data and
    # still count towards `stopped_duration_s`.
    while (
        len(trimmed) > 2
        and trimmed[-1].get("speed_mps") is not None
        and float(trimmed[-1]["speed_mps"]) < MOVING_SPEED_MPS
    ):
        trimmed.pop()
    return trimmed if len(trimmed) >= 2 else points


async def _load_for_match(rt: Runtime, trip_id: int):
    async with rt.session_factory() as session:
        trip = await session.get(Trip, trip_id)
        if trip is None:
            return None
        rows = await trip_points(session, trip_id)
        return trip.id, trip.device_id, trip, rows


async def _mark_failed(rt: Runtime, trip_id: int) -> None:
    """Mark a trip ``match_failed`` and release its device back to PARKED.

    Without releasing the device, a Valhalla outage would leave it stuck in FINALISING:
    the state machine ignores points while FINALISING, so every later fix would be
    archived but never start another trip. The trip row stays ``match_failed`` so the
    UI's "Re-match Trip" can retry it.
    """
    async with rt.session_factory() as session:
        trip = await session.get(Trip, trip_id)
        if trip is not None:
            trip.status = "match_failed"
            device = await session.get(Device, trip.device_id)
            if device is not None and device.active_trip_id == trip_id:
                device.active_trip_id = None
                device.state = PARKED
                ds = rt.device_states.get(device.id)
                if ds is not None:
                    ds.state = PARKED
                    ds.active_trip_id = None
                    ds.slow_since = None
                    ds.park_points = []
                    if device.last_lat is not None and device.last_lon is not None:
                        ds.park_anchor_lat = device.last_lat
                        ds.park_anchor_lon = device.last_lon
            await session.commit()


async def process_trip(rt: Runtime, trip_id: int, rematch: bool = False) -> dict[str, Any] | None:
    """Match one trip and commit results. Safe to call from API (rematch) and worker.

    The Valhalla call runs **outside** the ingestion lock (a long motorway match must not
    stall live telemetry); only the read and the write-back take the lock.
    """
    loaded = await _load_for_match(rt, trip_id)
    if loaded is None:
        return None
    _, device_id, trip_row, rows = loaded
    if not rows:
        await _mark_failed(rt, trip_id)
        return None

    points = [_point_for_match(row) for row in rows[:MAX_MATCH_POINTS]]
    points = trim_to_movement(points, trip_row.ended_at)
    options = rt.options_for(device_id)
    # Plan p11 item 5: label origin/destination from HA zones first, falling back to road
    # names ("Near <road>") only when neither end is inside a known place.
    start_zone = _zone_name_at(rt, points[0]["lat"], points[0]["lon"])
    end_zone = _zone_name_at(rt, points[-1]["lat"], points[-1]["lon"])
    if start_zone:
        options["start_place"] = start_zone
    if end_zone:
        options["end_place"] = end_zone
    options.setdefault("places", rt.zones_option())
    options.update(match_options(trip_row.travel_mode))
    if rt.should_run_trip_matching(options):
        try:
            result = await rt.matching.match_trip(points, options)
        except Exception as exc:
            log.error("match_trip failed for trip %s: %s", trip_id, exc)
            await _mark_failed(rt, trip_id)
            return None
    else:
        # No routing engine: finalise from raw GPS. The trip stays ``unmatched``
        # so the UI can offer a re-match once Valhalla is available.
        try:
            result = build_raw_trip_result(points, options)
        except Exception as exc:
            log.error("raw trip finalisation failed for trip %s: %s", trip_id, exc)
            await _mark_failed(rt, trip_id)
            return None

    async with rt.ingest_lock:
        async with rt.session_factory() as session:
            trip = await session.get(Trip, trip_id)
            if trip is None:  # pragma: no cover - deleted while matching
                return None
            device = await session.get(Device, device_id)

            trip_updates = result.get("trip") or {}
            # The matcher only ever saw the trimmed trace, so its end is authoritative.
            trip_updates["ended_at"] = int(points[-1]["ts_utc"])
            trip_updates["end_lat"] = float(points[-1]["lat"])
            trip_updates["end_lon"] = float(points[-1]["lon"])
            # The worker owns the status; never let the matcher mark a trip active again.
            # ``unmatched`` (raw GPS finalisation) and ``match_failed`` are preserved so
            # the UI can offer a re-match instead of pretending the trip was matched.
            incoming_status = trip_updates.get("status")
            trip_updates["status"] = (
                incoming_status
                if incoming_status in ("match_failed", "unmatched")
                else "completed"
            )
            await apply_trip_updates(session, trip, trip_updates)

            edges = result.get("edges") or []
            events = result.get("events") or []
            await replace_trip_edges(session, trip_id, edges)
            await replace_trip_events(session, trip_id, events)

            # Persist per-point speed limits for the speed-vs-limit chart.
            matched_points = result.get("points") or []
            by_ts: dict[int, float | None] = {}
            for p in matched_points:
                ts = p.get("ts_utc")
                if ts is None:
                    continue
                by_ts[int(ts)] = p.get("speed_limit_mph")
            if by_ts:
                stamps = list(by_ts)
                result_rows = await session.execute(
                    select(RawPoint).where(
                        RawPoint.trip_id == trip_id, RawPoint.ts_utc.in_(stamps)
                    )
                )
                for row in result_rows.scalars():
                    row.speed_limit_mph = by_ts.get(int(row.ts_utc))
                await session.commit()

            # Counters reflect what was actually stored.
            trip.speeding_event_count = sum(
                1 for e in events if e.get("event_type") == "speeding"
            )
            trip.harsh_brake_count = sum(
                1 for e in events if e.get("event_type") == "harsh_brake"
            )
            trip.rapid_accel_count = sum(
                1 for e in events if e.get("event_type") == "rapid_accel"
            )
            await session.commit()
            await session.refresh(trip)

            # FINALISING -> PARKED for the device that owned this trip.
            if device is not None and device.active_trip_id == trip_id:
                device.active_trip_id = None
                device.state = PARKED
                ds = rt.device_states.get(device.id)
                if ds is not None:
                    ds.state = PARKED
                    ds.active_trip_id = None
                    ds.slow_since = None
                    ds.park_points = []
                    if device.last_lat is not None and device.last_lon is not None:
                        ds.park_anchor_lat = device.last_lat
                        ds.park_anchor_lon = device.last_lon
                await session.commit()

            trip_snapshot = trip_dict(trip)
            device_snapshot = (
                (await live_devices(session, [device]))[0] if device is not None else None
            )
            device_name = device.name if device is not None else None

    if device_snapshot is not None:
        await rt.ha.publish_device(device_snapshot, trip_snapshot)
        await rt.ha.fire_event(
            "whereabouts_trip_ended",
            {
                "device": device_name,
                "trip_id": trip_snapshot["id"],
                "travel_mode": trip_snapshot.get("travel_mode"),
                "start_place": trip_snapshot.get("start_place"),
                "end_place": trip_snapshot.get("end_place"),
                "road_distance_m": trip_snapshot.get("road_distance_m"),
                "total_duration_s": trip_snapshot.get("total_duration_s"),
                "max_speed_mph": trip_snapshot.get("max_speed_mph"),
                "speeding_event_count": trip_snapshot.get("speeding_event_count"),
                "harsh_brake_count": trip_snapshot.get("harsh_brake_count"),
            },
        )
    await rt.broadcast()
    return {"trip": trip_snapshot}


async def worker_loop(rt: Runtime) -> None:
    """Consume finalisation requests forever."""
    log.info("finalisation worker started")
    while True:
        try:
            job = await rt.trip_queue.get()
        except asyncio.CancelledError:  # pragma: no cover
            raise
        try:
            trip_id = int(job["trip_id"])
            await process_trip(rt, trip_id, rematch=bool(job.get("rematch")))
        except Exception as exc:  # pragma: no cover
            log.exception("worker job failed: %s", exc)
        finally:
            rt.trip_queue.task_done()
