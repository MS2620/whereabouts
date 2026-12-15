"""Ingestion pipeline: pre-filter, persistence, trip state machine, live matching, HA sync."""
from __future__ import annotations

import hmac
import logging
from typing import Any

from sqlalchemy import or_, select, update

from .geo import haversine_m
from .models import Device, RawPoint, Trip
from .prefilter import dedupe_points, evaluate_point
from .roads import drop_stale_road, note_matched_road, request_road
from .runtime import Runtime
from .state_machine import DWELL_PENDING, FINALISING, MOVING, PARKED, Transition, step
from .store import (
    apply_device_updates,
    create_trip,
    get_device,
    recent_valid_points,
)
from .travel_mode import BICYCLE, PEDESTRIAN, match_options

log = logging.getLogger("whereabouts.pipeline")

LIVE_MATCH_MIN_INTERVAL_S = 3
LIVE_MATCH_POINTS = 20
VALID_LOOKBACK_S = 600

ACTIVE_STATES = {MOVING, DWELL_PENDING}


def _place_at(lat: float, lon: float, zones: list[dict[str, Any]]) -> dict[str, Any] | None:
    for zone in zones:
        zlat, zlon = zone.get("lat"), zone.get("lon")
        if zlat is None or zlon is None:
            continue
        radius = float(zone.get("radius_m") or zone.get("radius") or 100.0)
        if haversine_m(float(zlat), float(zlon), lat, lon) <= radius:
            return zone
    return None


def _point_dict(point: dict[str, Any]) -> dict[str, Any]:
    """Shape a stored point like the matching contract expects (UTC seconds, ints)."""
    return {
        "ts_utc": int(point["ts_utc"]),
        "lat": float(point["lat"]),
        "lon": float(point["lon"]),
        "accuracy_m": point.get("accuracy_m"),
        "speed_mps": point.get("speed_mps"),
        "bearing_deg": point.get("bearing_deg"),
        "activity": point.get("activity"),
    }


async def ingest_points(
    rt: Runtime, device: Device, points: list[dict[str, Any]]
) -> dict[str, Any]:
    """Run one ingestion batch (already normalised) for a device."""
    if not points:
        return {"stored": 0, "valid": 0, "rejected": 0, "trips_started": 0, "trips_finished": 0}

    points = dedupe_points(points)
    authenticated_token_hash = device.token_hash
    device_id = device.id
    stored = valid_count = rejected = started = finished = 0
    live_candidate_ts: int | None = None
    ha_events: list[tuple[str, dict[str, Any]]] = []
    publish = False

    async with rt.ingest_lock:
        async with rt.session_factory() as session:
            device = await get_device(session, device_id)
            # Re-check the authenticated hash under the lock: the device may have been
            # rotated, deleted or recreated (id reused) while this request was in flight.
            if (
                device is None
                or not authenticated_token_hash
                or not hmac.compare_digest(device.token_hash or "", authenticated_token_hash)
            ):
                # Nothing was stored: the listener answers 401 instead of acknowledging it.
                return {
                    "stored": 0,
                    "valid": 0,
                    "rejected": 0,
                    "trips_started": 0,
                    "trips_finished": 0,
                    "unauthorized": True,
                }
            ds = rt.state_for(device)
            if ds.active_trip_id is not None and ds.mode is None:
                # After a restart only the trip row knows how this journey is being made.
                trip = await session.get(Trip, ds.active_trip_id)
                ds.mode = trip.travel_mode if trip is not None else None

            # Idempotency: skip any fix already stored for this device+timestamp.
            stamps = [int(p["ts_utc"]) for p in points]
            existing = await session.execute(
                select(RawPoint.ts_utc).where(
                    RawPoint.device_id == device.id, RawPoint.ts_utc.in_(stamps)
                )
            )
            known = set(existing.scalars())
            if known:
                points = [p for p in points if int(p["ts_utc"]) not in known]
                if not points:
                    return {
                        "stored": 0,
                        "valid": 0,
                        "rejected": 0,
                        "trips_started": 0,
                        "trips_finished": 0,
                    }

            earliest = int(points[0]["ts_utc"]) - VALID_LOOKBACK_S
            # Only fixes strictly before this batch: an old (replayed) batch still needs the
            # fixes that preceded it, not the newer ones already stored.
            prior_rows = await recent_valid_points(
                session, device.id, earliest, limit=12, before_ts=int(points[0]["ts_utc"])
            )
            prev_valid: list[dict[str, Any]] = [
                {
                    "ts_utc": row.ts_utc,
                    "lat": row.lat,
                    "lon": row.lon,
                    "speed_mps": row.speed_mps,
                    "accuracy_m": row.accuracy_m,
                    "activity": row.activity,
                }
                for row in prior_rows
                if int(row.ts_utc) < int(points[0]["ts_utc"])
            ]

            new_points: list[RawPoint] = []
            transitions: list[Transition] = []
            # Newest fix already reflected on the device row. A delayed offline batch is
            # archived and replayed, but must never rewind the live position, place, battery
            # or dwell anchor to older coordinates.
            prev_last_seen = device.last_seen_ts
            now_ts = rt.now_ts()
            heartbeat: dict[str, Any] | None = None  # newest parked fix that did not move

            for point in points:
                # Out-of-order safety: a fix older than the newest one already fed to the
                # state machine is stored (for the raw archive and trip replay) but never
                # rewinds a live transition.
                stale = ds.last_valid_ts is not None and int(point["ts_utc"]) <= ds.last_valid_ts
                is_valid, reason = evaluate_point(
                    point, prev_valid, ds.state, park_anchor=ds.park_anchor, now_ts=now_ts
                )
                point["is_valid"] = is_valid
                point["reject_reason"] = reason
                stored += 1
                if not is_valid:
                    rejected += 1
                    row = RawPoint(
                        device_id=device.id,
                        ts_utc=int(point["ts_utc"]),
                        lat=float(point["lat"]),
                        lon=float(point["lon"]),
                        accuracy_m=point.get("accuracy_m"),
                        speed_mps=point.get("speed_mps"),
                        bearing_deg=point.get("bearing_deg"),
                        altitude_m=point.get("altitude_m"),
                        activity=point.get("activity"),
                        battery_pct=point.get("battery_pct"),
                        is_valid=False,
                        reject_reason=reason,
                    )
                    session.add(row)
                    new_points.append(row)
                    if reason == "starburst":
                        heartbeat = point
                    continue

                valid_count += 1
                prev_valid.append(point)
                if len(prev_valid) > 12:
                    prev_valid = prev_valid[-12:]

                row = RawPoint(
                    device_id=device.id,
                    ts_utc=int(point["ts_utc"]),
                    lat=float(point["lat"]),
                    lon=float(point["lon"]),
                    accuracy_m=point.get("accuracy_m"),
                    speed_mps=point.get("speed_mps"),
                    bearing_deg=point.get("bearing_deg"),
                    altitude_m=point.get("altitude_m"),
                    activity=point.get("activity"),
                    battery_pct=point.get("battery_pct"),
                    is_valid=True,
                )
                if ds.state in ACTIVE_STATES and ds.active_trip_id:
                    row.trip_id = ds.active_trip_id
                elif ds.state == FINALISING and ds.active_trip_id:
                    row.trip_id = ds.active_trip_id
                session.add(row)
                new_points.append(row)

                if stale:
                    continue

                previous_trip_id = ds.active_trip_id
                batch = step(
                    ds,
                    point,
                    trip_dwell_seconds=rt.effective_trip_dwell_seconds(),
                    zone_dwell_seconds=rt.effective_zone_dwell_seconds(),
                    active_trip_id=ds.active_trip_id,
                    zones=rt.zones,
                )
                for tr in batch:
                    if tr.kind == "trip_started":
                        started_at = int(tr.extra["started_at"])
                        start_lat = float(tr.extra["start_lat"])
                        start_lon = float(tr.extra["start_lon"])
                        # Where it began, not where it was recognised as a journey.
                        place = _place_at(start_lat, start_lon, rt.zones)
                        trip = await create_trip(
                            session,
                            device_id=device.id,
                            started_at=started_at,
                            start_lat=start_lat,
                            start_lon=start_lon,
                            start_place=place.get("name") if place else None,
                            travel_mode=tr.extra["mode"],
                        )
                        tr.trip_id = trip.id
                        ds.active_trip_id = trip.id
                        ds.state = MOVING
                        device.active_trip_id = trip.id
                        device.state = MOVING
                        started += 1
                        # Start backdating: the fixes since it began belong to this trip, also
                        # those first counted as the end of the trip before it.
                        unclaimed = RawPoint.trip_id.is_(None)
                        if previous_trip_id is not None:
                            unclaimed = or_(unclaimed, RawPoint.trip_id == previous_trip_id)
                        await session.execute(
                            update(RawPoint)
                            .where(
                                RawPoint.device_id == device.id,
                                RawPoint.ts_utc >= started_at,
                                RawPoint.ts_utc <= int(point["ts_utc"]),
                                RawPoint.is_valid.is_(True),
                                unclaimed,
                            )
                            .values(trip_id=trip.id)
                        )
                        transitions.append(tr)
                    elif tr.kind == "trip_finalising" and tr.trip_id:
                        trip = await session.get(Trip, tr.trip_id)
                        if trip is not None:
                            trip.status = "finalising"
                            trip.ended_at = int(tr.extra.get("ended_at") or point["ts_utc"])
                            trip.end_lat = float(tr.extra.get("end_lat") or point["lat"])
                            trip.end_lon = float(tr.extra.get("end_lon") or point["lon"])
                            place = _place_at(trip.end_lat, trip.end_lon, rt.zones)
                            if place:
                                trip.end_place = place.get("name")
                        transitions.append(tr)
                    elif tr.kind == "mode_changed" and tr.trip_id:
                        trip = await session.get(Trip, tr.trip_id)
                        if trip is not None:
                            trip.travel_mode = tr.extra["mode"]
                        transitions.append(tr)
                    else:
                        transitions.append(tr)

                if ds.state == MOVING and ds.active_trip_id:
                    live_candidate_ts = int(point["ts_utc"])

            # Device-level fields from the newest valid point.
            latest = None
            for p in reversed(points):
                if p.get("is_valid"):
                    latest = p
                    break
            if latest is not None:
                latest_ts = int(latest["ts_utc"])
                if prev_last_seen is not None and latest_ts <= int(prev_last_seen):
                    # Entirely historical batch: nothing here is newer than what the device
                    # already shows, so skip the live-field and place-transition update.
                    latest = None
            if latest is not None:
                device.last_lat = float(latest["lat"])
                device.last_lon = float(latest["lon"])
                device.last_seen_ts = int(latest["ts_utc"])
                if latest.get("battery_pct") is not None:
                    device.battery_pct = latest["battery_pct"]
                if latest.get("is_charging") is not None:
                    device.is_charging = bool(latest["is_charging"])
                if latest.get("bearing_deg") is not None:
                    device.last_bearing = latest["bearing_deg"]
                if latest.get("speed_mps") is not None:
                    device.last_speed_mph = round(float(latest["speed_mps"]) * 2.2369362920544, 1)
                elif ds.mode == PEDESTRIAN and ds.state in ACTIVE_STATES:
                    device.last_speed_mph = None  # often unknown on foot; not the last drive's
                if ds.mode in (BICYCLE, PEDESTRIAN) and ds.state in ACTIVE_STATES:
                    device.speed_limit_mph = None  # road limits are for drivers
                # Place dwell tracking (HA zones). Events are queued and fired after the
                # commit so a slow Supervisor call can never hold the ingestion lock.
                place = _place_at(device.last_lat, device.last_lon, rt.zones)
                new_place = place.get("name") if place else None
                old_place = device.last_place_name
                if new_place != old_place:
                    if old_place:
                        ha_events.append(
                            (
                                "whereabouts_place_exited",
                                {
                                    "device": device.name,
                                    "place": old_place,
                                    "ts_utc": int(latest["ts_utc"]),
                                },
                            )
                        )
                    if new_place:
                        device.place_entered_at = int(latest["ts_utc"])
                        ha_events.append(
                            (
                                "whereabouts_place_entered",
                                {
                                    "device": device.name,
                                    "place": new_place,
                                    "ts_utc": int(latest["ts_utc"]),
                                },
                            )
                        )
                    else:
                        device.place_entered_at = None
                    device.last_place_name = new_place
                if ds.state == PARKED:
                    ds.park_anchor_lat, ds.park_anchor_lon = device.last_lat, device.last_lon

            # A suppressed parked fix keeps the position still, but the phone did report.
            if heartbeat is not None and int(heartbeat["ts_utc"]) > int(device.last_seen_ts or 0):
                device.last_seen_ts = int(heartbeat["ts_utc"])
                if heartbeat.get("battery_pct") is not None:
                    device.battery_pct = heartbeat["battery_pct"]
                if heartbeat.get("is_charging") is not None:
                    device.is_charging = bool(heartbeat["is_charging"])
            else:
                heartbeat = None

            device.state = ds.state
            device.active_trip_id = ds.active_trip_id
            drop_stale_road(device, ds)
            await session.commit()

            # Transition events, queued after the DB commit.
            for tr in transitions:
                if tr.kind == "trip_started":
                    trip = await session.get(Trip, tr.trip_id) if tr.trip_id else None
                    ha_events.append(
                        (
                            "whereabouts_trip_started",
                            {
                                "device": device.name,
                                "trip_id": trip.id if trip else None,
                                "travel_mode": trip.travel_mode if trip else None,
                                "started_at": trip.started_at if trip else None,
                                "start_place": trip.start_place if trip else None,
                            },
                        )
                    )
                    if trip is not None:
                        publish = True
                elif tr.kind == "trip_finalising" and tr.trip_id:
                    await rt.trip_queue.put({"trip_id": tr.trip_id, "rematch": False})
                    finished += 1

            # Live road following for active trips.
            live_ts = device.last_live_match_ts
            matched: bool | None = None  # None: no live match was due
            live_disabled = False
            live_enabled = rt.should_run_live_matching()
            if (
                ds.state == MOVING
                and latest is not None  # a replayed batch must not rename the live road
                and ds.active_trip_id
                and live_candidate_ts is not None
                and (live_ts is None or live_candidate_ts - int(live_ts) >= LIVE_MATCH_MIN_INTERVAL_S)
            ):
                if live_enabled:
                    matched = await _live_match(
                        rt, session, device, ds.active_trip_id, live_candidate_ts, ds.mode
                    )
                else:
                    # No map-matching engine: keep drawing the raw GPS trail and stop
                    # advertising a stale snapped position or road.
                    await _raw_live_trail(
                        rt, session, device, ds.active_trip_id, live_candidate_ts
                    )
                    live_disabled = True
            # While driving, publish at the live match rate; otherwise whenever the phone
            # reported, or leaving a zone on foot never reaches Home Assistant.
            if matched is not None or live_disabled or (
                ds.state != MOVING and (latest is not None or heartbeat is not None)
            ):
                publish = True
            if matched:
                note_matched_road(device, ds)
            elif not live_disabled and (ds.state != MOVING or matched is False):
                # Trace matching names the road while driving; a single-point lookup only
                # covers phones it cannot serve. It runs after this request returns.
                request_road(rt, device, ds)

    # HA notifications happen outside the lock (both adapters are best-effort).
    for name, data in ha_events:
        await rt.ha.fire_event(name, data)
    if publish:
        await rt.publish_live(device_id)
    await rt.broadcast()
    return {
        "stored": stored,
        "valid": valid_count,
        "rejected": rejected,
        "trips_started": started,
        "trips_finished": finished,
    }


async def _raw_live_trail(
    rt: Runtime, session, device: Device, trip_id: int, as_of_ts: int
) -> None:
    """Draw the live trail from raw GPS when map matching is unavailable.

    The trail is ``[[lon, lat], ...]`` capped at the matcher's ``trail_limit``.  A
    snapped position from an earlier matched stretch is cleared so the UI never
    plots a stale "on this road" marker for a drive we cannot match.
    """
    rows = await recent_valid_points(
        session, device.id, as_of_ts - 300, limit=LIVE_MATCH_POINTS, before_ts=as_of_ts + 1
    )
    rows = [r for r in rows if r.trip_id == trip_id] or rows
    existing = device.trail_json if isinstance(device.trail_json, list) else []
    trail = [list(coord) for coord in existing if isinstance(coord, (list, tuple)) and len(coord) == 2]
    for row in rows:
        coord = [round(float(row.lon), 6), round(float(row.lat), 6)]
        if not trail or trail[-1] != coord:
            trail.append(coord)
    limit = int(rt.MATCH_DEFAULTS.get("trail_limit") or 250)
    device.trail_json = trail[-limit:]
    device.last_snapped_lat = None
    device.last_snapped_lon = None
    device.last_live_match_ts = as_of_ts
    await session.commit()


async def _live_match(
    rt: Runtime, session, device: Device, trip_id: int, as_of_ts: int, mode: str | None
) -> bool:
    """Apply a live trace match; False when the recent fixes could not be matched."""
    # Bound the upper edge too: on a replay the newest stored fixes may be *after* this
    # batch, and feeding future-of-batch points to a live match would snap backwards.
    rows = await recent_valid_points(
        session, device.id, as_of_ts - 300, limit=LIVE_MATCH_POINTS, before_ts=as_of_ts + 1
    )
    rows = [r for r in rows if r.trip_id == trip_id] or rows
    if len(rows) < 2:
        return False
    points = [_point_dict({
        "ts_utc": r.ts_utc,
        "lat": r.lat,
        "lon": r.lon,
        "accuracy_m": r.accuracy_m,
        "speed_mps": r.speed_mps,
        "bearing_deg": r.bearing_deg,
        "activity": r.activity,
    }) for r in rows]
    options = {**rt.options_for(device.id), **match_options(mode)}
    try:
        updates = await rt.matching.live_match(points, options)
    except Exception as exc:
        log.warning("live_match failed for device %s: %s", device.id, exc)
        return False
    if not isinstance(updates, dict) or not updates:
        return False
    await apply_device_updates(session, device, updates)
    device.last_live_match_ts = as_of_ts
    await session.commit()
    return True
