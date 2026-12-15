"""Database access helpers and JSON serialisers shared by ingestion, worker and API."""
from __future__ import annotations

import hmac
import json
from datetime import datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .geo import haversine_m
from .models import Device, DrivingEvent, Place, RawPoint, Trip, TripEdge
from .security import hash_token

UK_TZ = ZoneInfo("Europe/London")

SAFE_DEVICE_FIELDS = (
    "id",
    "name",
    "ha_person_entity",
    "avatar_url",
    "last_lat",
    "last_lon",
    "last_snapped_lat",
    "last_snapped_lon",
    "last_bearing",
    "last_road_name",
    "last_speed_mph",
    "speed_limit_mph",
    "last_place_name",
    "place_entered_at",
    "battery_pct",
    "is_charging",
    "last_seen_ts",
    "state",
)

TRIP_FIELDS = (
    "id",
    "device_id",
    "status",
    "travel_mode",
    "started_at",
    "ended_at",
    "start_place",
    "end_place",
    "start_lat",
    "start_lon",
    "end_lat",
    "end_lon",
    "road_distance_m",
    "raw_distance_m",
    "total_duration_s",
    "moving_duration_s",
    "stopped_duration_s",
    "avg_moving_mph",
    "max_speed_mph",
    "speeding_event_count",
    "harsh_brake_count",
    "rapid_accel_count",
    "matched_polyline6",
    "match_confidence",
)

EDGE_FIELDS = (
    "id",
    "trip_id",
    "seq",
    "way_id",
    "road_name",
    "road_class",
    "length_m",
    "speed_limit_mph",
    "speed_limit_source",
    "avg_observed_mph",
    "max_observed_mph",
    "begin_shape_idx",
    "end_shape_idx",
)

EVENT_FIELDS = (
    "id",
    "trip_id",
    "ts_utc",
    "event_type",
    "lat",
    "lon",
    "road_name",
    "observed_mph",
    "limit_mph",
    "accel_mps2",
    "duration_s",
    "severity",
)

POINT_FIELDS = (
    "id",
    "device_id",
    "ts_utc",
    "lat",
    "lon",
    "accuracy_m",
    "speed_mps",
    "bearing_deg",
    "altitude_m",
    "activity",
    "battery_pct",
    "is_valid",
    "reject_reason",
    "trip_id",
    "speed_limit_mph",
)


def _row_dict(row: Any, fields: Iterable[str]) -> dict[str, Any]:
    return {field: getattr(row, field, None) for field in fields}


# A snapped position further than this from the latest fix no longer describes it. Covers
# the matcher's 45 m search radius.
SNAP_MAX_OFFSET_M = 50.0


def _snap_is_current(device: Device) -> bool:
    """Whether the last live match still describes where the device is.

    Only live matching writes the snapped position, so it goes stale once the trip ends,
    when a match fails, or when fixes are too sparse to match.
    """
    position = (device.last_snapped_lat, device.last_snapped_lon, device.last_lat, device.last_lon)
    if device.state != "MOVING" or None in position:
        return False
    return haversine_m(*position) <= SNAP_MAX_OFFSET_M


def device_safe(device: Device) -> dict[str, Any]:
    data = _row_dict(device, SAFE_DEVICE_FIELDS)
    if not _snap_is_current(device):
        # The UI and the HA tracker prefer the snapped position and fall back to the fix.
        data["last_snapped_lat"] = data["last_snapped_lon"] = None
    trail = device.trail_json or []
    if isinstance(trail, str):  # defensive: legacy rows may hold serialised JSON
        try:
            trail = json.loads(trail)
        except ValueError:
            trail = []
    data["trail"] = trail
    return data


async def live_devices(session: AsyncSession, devices: list[Device]) -> list[dict[str, Any]]:
    """Public device rows plus ``travel_mode`` of the trip in progress (None without one)."""
    trip_ids = [d.active_trip_id for d in devices if d.active_trip_id is not None]
    modes: dict[int, str] = {}
    if trip_ids:
        rows = await session.execute(select(Trip.id, Trip.travel_mode).where(Trip.id.in_(trip_ids)))
        modes = {trip_id: mode for trip_id, mode in rows}
    return [{**device_safe(d), "travel_mode": modes.get(d.active_trip_id)} for d in devices]


def trip_dict(trip: Trip) -> dict[str, Any]:
    data = _row_dict(trip, TRIP_FIELDS)
    data["lead_in_geojson"] = trip.lead_in_geojson
    data["lead_out_geojson"] = trip.lead_out_geojson
    data["road_summary_json"] = trip.road_summary_json
    return data


def edge_dict(edge: TripEdge) -> dict[str, Any]:
    data = _row_dict(edge, EDGE_FIELDS)
    # Valhalla way_ids are numeric; the UI keys placement on them as integers, while the
    # column is TEXT so oversized ids can never overflow.
    way_id = data.get("way_id")
    if isinstance(way_id, str) and way_id.isdigit():
        try:
            data["way_id"] = int(way_id)
        except ValueError:  # pragma: no cover
            pass
    return data


def event_dict(event: DrivingEvent) -> dict[str, Any]:
    return _row_dict(event, EVENT_FIELDS)


def point_dict(point: RawPoint) -> dict[str, Any]:
    return _row_dict(point, POINT_FIELDS)


def place_dict(place: Place) -> dict[str, Any]:
    return {
        "id": place.id,
        "source": place.source,
        "ha_entity_id": place.ha_entity_id,
        "name": place.name,
        "lat": place.lat,
        "lon": place.lon,
        "radius_m": place.radius_m,
        "icon": place.icon,
    }


async def get_device_by_token(session: AsyncSession, token: str) -> Device | None:
    """Find the device owning `token`, verifying in constant time.

    The device is not named in the request, so every stored hash is compared with
    ``hmac.compare_digest`` and the loop never exits early, which keeps the cost
    independent of *which* device matched (or that none did).
    """
    token_hash = hash_token(token)
    result = await session.execute(select(Device))
    matched: Device | None = None
    for device in result.scalars():
        if hmac.compare_digest(token_hash, device.token_hash or ""):
            matched = device
    return matched


async def get_device(session: AsyncSession, device_id: int) -> Device | None:
    return await session.get(Device, device_id)


async def list_devices(session: AsyncSession) -> list[Device]:
    result = await session.execute(select(Device).order_by(Device.id))
    return list(result.scalars())


async def create_device(
    session: AsyncSession, name: str, token_hash: str
) -> Device:
    device = Device(name=name, token_hash=token_hash, state="PARKED")
    session.add(device)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ValueError("device name already exists")
    await session.refresh(device)
    return device


async def rotate_device_token(
    session: AsyncSession, device: Device, new_token_hash: str
) -> Device:
    """Replace the stored token hash immediately, keeping all other device data."""
    device.token_hash = new_token_hash
    await session.commit()
    await session.refresh(device)
    return device


async def device_has_associated_data(session: AsyncSession, device: Device) -> bool:
    """True when deleting ``device`` would discard or orphan stored data."""
    if device.state not in (None, "PARKED") or device.active_trip_id is not None:
        return True
    for field in (
        "ha_person_entity",
        "avatar_url",
        "last_lat",
        "last_lon",
        "last_snapped_lat",
        "last_snapped_lon",
        "last_bearing",
        "last_road_name",
        "last_speed_mph",
        "last_place_name",
        "place_entered_at",
        "battery_pct",
        "is_charging",
        "last_seen_ts",
        "speed_limit_mph",
        "last_live_match_ts",
    ):
        if getattr(device, field, None) is not None:
            return True
    if device.trail_json:
        return True
    if device.park_anchors_json:
        return True
    checks = (
        select(RawPoint.id).where(RawPoint.device_id == device.id).limit(1),
        select(Trip.id).where(Trip.device_id == device.id).limit(1),
        select(DrivingEvent.id)
        .join(Trip, DrivingEvent.trip_id == Trip.id)
        .where(Trip.device_id == device.id)
        .limit(1),
        select(TripEdge.id)
        .join(Trip, TripEdge.trip_id == Trip.id)
        .where(Trip.device_id == device.id)
        .limit(1),
    )
    for query in checks:
        if (await session.execute(query)).scalar_one_or_none() is not None:
            return True
    return False


async def delete_unused_device(session: AsyncSession, device: Device) -> None:
    """Delete a device row only; never cascade to points, trips or other history."""
    await session.delete(device)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ValueError("device has associated data") from exc


async def recent_valid_points(
    session: AsyncSession,
    device_id: int,
    since_ts: int,
    limit: int = 1500,
    before_ts: int | None = None,
) -> list[RawPoint]:
    query = select(RawPoint).where(
        RawPoint.device_id == device_id,
        RawPoint.is_valid.is_(True),
        RawPoint.ts_utc >= since_ts,
    )
    if before_ts is not None:
        query = query.where(RawPoint.ts_utc < before_ts)
    result = await session.execute(
        query
        # Select the *newest* ``limit`` fixes in the window, then present them in
        # chronological order. Ordering ascending before LIMIT returned the oldest rows,
        # so once a trip held more than ``limit`` points the live matcher kept re-feeding
        # the same early fixes and the snapped trail stopped advancing.
        .order_by(RawPoint.ts_utc.desc())
        .limit(limit)
    )
    rows = list(result.scalars())
    rows.reverse()
    return rows


async def trip_points(session: AsyncSession, trip_id: int) -> list[RawPoint]:
    result = await session.execute(
        select(RawPoint).where(RawPoint.trip_id == trip_id).order_by(RawPoint.ts_utc)
    )
    return list(result.scalars())


async def create_trip(
    session: AsyncSession,
    device_id: int,
    started_at: int,
    start_lat: float,
    start_lon: float,
    start_place: str | None = None,
    travel_mode: str = "auto",
) -> Trip:
    trip = Trip(
        device_id=device_id,
        status="active",
        travel_mode=travel_mode,
        started_at=int(started_at),
        start_lat=start_lat,
        start_lon=start_lon,
        start_place=start_place,
        speeding_event_count=0,
        harsh_brake_count=0,
        rapid_accel_count=0,
    )
    session.add(trip)
    await session.commit()
    await session.refresh(trip)
    return trip


async def list_trips_for_date(
    session: AsyncSession, device_id: int, date_str: str
) -> list[Trip]:
    day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UK_TZ)
    start_ts = int(day.timestamp())
    # Use the actual next-midnight wall time so the 23 h / 25 h UK DST-change days do not
    # leak an hour of the neighbouring day's trips.
    end_ts = int((day + timedelta(days=1)).timestamp())
    result = await session.execute(
        select(Trip)
        .where(
            Trip.device_id == device_id,
            Trip.started_at < end_ts,
            (Trip.ended_at.is_(None)) | (Trip.ended_at >= start_ts),
        )
        .order_by(Trip.started_at)
    )
    return list(result.scalars())


async def list_edges(session: AsyncSession, trip_id: int) -> list[TripEdge]:
    result = await session.execute(
        select(TripEdge).where(TripEdge.trip_id == trip_id).order_by(TripEdge.seq)
    )
    return list(result.scalars())


async def list_events(session: AsyncSession, trip_id: int) -> list[DrivingEvent]:
    result = await session.execute(
        select(DrivingEvent)
        .where(DrivingEvent.trip_id == trip_id)
        .order_by(DrivingEvent.ts_utc, DrivingEvent.id)
    )
    return list(result.scalars())


async def list_places(session: AsyncSession) -> list[Place]:
    result = await session.execute(select(Place).order_by(Place.id))
    return list(result.scalars())


async def replace_trip_edges(
    session: AsyncSession, trip_id: int, edges: list[dict[str, Any]]
) -> None:
    await session.execute(delete(TripEdge).where(TripEdge.trip_id == trip_id))
    for index, edge in enumerate(edges):
        session.add(
            TripEdge(
                trip_id=trip_id,
                seq=int(edge.get("seq", index)),
                way_id=str(edge["way_id"]) if edge.get("way_id") is not None else None,
                road_name=edge.get("road_name"),
                road_class=edge.get("road_class"),
                length_m=edge.get("length_m"),
                speed_limit_mph=edge.get("speed_limit_mph"),
                speed_limit_source=edge.get("speed_limit_source"),
                avg_observed_mph=edge.get("avg_observed_mph"),
                max_observed_mph=edge.get("max_observed_mph"),
                begin_shape_idx=edge.get("begin_shape_idx"),
                end_shape_idx=edge.get("end_shape_idx"),
            )
        )
    await session.commit()


async def replace_trip_events(
    session: AsyncSession, trip_id: int, events: list[dict[str, Any]]
) -> None:
    await session.execute(delete(DrivingEvent).where(DrivingEvent.trip_id == trip_id))
    for event in events:
        session.add(
            DrivingEvent(
                trip_id=trip_id,
                ts_utc=event.get("ts_utc"),
                event_type=str(event.get("event_type") or event.get("type") or "speeding"),
                lat=event.get("lat"),
                lon=event.get("lon"),
                road_name=event.get("road_name"),
                observed_mph=event.get("observed_mph"),
                limit_mph=event.get("limit_mph"),
                accel_mps2=event.get("accel_mps2"),
                duration_s=event.get("duration_s"),
                severity=event.get("severity"),
            )
        )
    await session.commit()


TRIP_UPDATABLE_FIELDS = set(TRIP_FIELDS) - {"id", "device_id"} | {
    "lead_in_geojson",
    "lead_out_geojson",
    "road_summary_json",
}


async def apply_trip_updates(
    session: AsyncSession, trip: Trip, updates: dict[str, Any]
) -> Trip:
    for key, value in updates.items():
        if key in TRIP_UPDATABLE_FIELDS:
            setattr(trip, key, value)
    await session.commit()
    await session.refresh(trip)
    return trip


DEVICE_UPDATABLE_FIELDS = set(SAFE_DEVICE_FIELDS) | {
    "token_hash",
    "active_trip_id",
    "park_anchors_json",
    "last_live_match_ts",
}


async def apply_device_updates(
    session: AsyncSession, device: Device, updates: dict[str, Any]
) -> Device:
    changed = False
    for key, value in updates.items():
        if key in ("token", "token_hash"):
            continue  # never allow token material to be written from matching output
        if key == "trail":
            device.trail_json = value if isinstance(value, list) else []
            changed = True
        elif key in DEVICE_UPDATABLE_FIELDS and key != "id":
            setattr(device, key, value)
            changed = True
    if changed:
        await session.commit()
        await session.refresh(device)
    return device


async def sync_places(session: AsyncSession, zones: list[dict[str, Any]]) -> list[Place]:
    """Upsert HA zones into places and remove zones that disappeared from HA."""
    existing = await list_places(session)
    by_entity = {p.ha_entity_id: p for p in existing if p.ha_entity_id}
    seen: set[str] = set()
    for zone in zones or []:
        entity_id = zone.get("ha_entity_id") or zone.get("entity_id") or zone.get("id")
        name = zone.get("name")
        lat = zone.get("lat")
        lon = zone.get("lon")
        if not entity_id or not name or lat is None or lon is None:
            continue
        entity_id = str(entity_id)
        seen.add(entity_id)
        place = by_entity.get(entity_id)
        if place is None:
            place = Place(source="ha_zone", ha_entity_id=entity_id, name=str(name),
                          lat=float(lat), lon=float(lon))
            session.add(place)
        place.name = str(name)
        place.lat = float(lat)
        place.lon = float(lon)
        place.radius_m = zone.get("radius_m") or zone.get("radius") or 100.0
        place.icon = zone.get("icon")
        place.source = "ha_zone"
    for entity_id, place in by_entity.items():
        if entity_id not in seen:
            await session.delete(place)
    await session.commit()
    return await list_places(session)
