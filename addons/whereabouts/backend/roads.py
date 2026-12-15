"""Keeps ``Device.last_road_name`` describing where the device is now.

While driving, live trace matching names the road. Otherwise (parked, dwelling, or too few
fixes to match) the position is looked up once with Valhalla ``/locate`` in a background
task, and again only after the device has moved. A name is dropped as soon as the device is
too far from where it was resolved, so a failed match or lookup never leaves an old road.

All ``DeviceState`` changes happen while the caller holds ``rt.ingest_lock``, or between
awaits of the single lookup task for that device.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from .geo import haversine_m
from .state_machine import MOVING, DeviceState
from .store import get_device

if TYPE_CHECKING:
    from .models import Device
    from .runtime import Runtime

log = logging.getLogger("whereabouts.roads")

# Moving less than this keeps the resolved road (GPS wander, same stretch of street).
ROAD_LOOKUP_MOVE_M = 25.0
# Beyond this a name is wrong even while waiting for a refresh. Covers the distance driven
# at motorway speed between throttled live matches.
ROAD_STALE_M = 100.0
ROAD_RETRY_S = 60.0


def _moved_m(device: Device, position: tuple[float | None, float | None]) -> float:
    if None in position or device.last_lat is None or device.last_lon is None:
        return float("inf")
    return haversine_m(position[0], position[1], device.last_lat, device.last_lon)


def _resolved(device: Device, ds: DeviceState, *, checked: bool) -> None:
    ds.road_lat, ds.road_lon = device.last_lat, device.last_lon
    ds.road_checked = checked


def drop_stale_road(device: Device, ds: DeviceState) -> None:
    """Forget a road name resolved too far from the device's current position."""
    # Parked inside a zone nothing refreshes the name, so it gets no grace distance.
    refreshed = ds.state == MOVING or not device.last_place_name
    limit = ROAD_STALE_M if refreshed else ROAD_LOOKUP_MOVE_M
    if _moved_m(device, (ds.road_lat, ds.road_lon)) > limit:
        device.last_road_name = None
        ds.road_lat = ds.road_lon = None
        ds.road_checked = False


def note_matched_road(device: Device, ds: DeviceState) -> None:
    """Record that a live match just set (or cleared) the road name."""
    # Unnamed or unmatched: try one lookup if the device stops here.
    _resolved(device, ds, checked=bool(device.last_road_name))
    ds.road_wanted = None  # the match supersedes any lookup in flight


def request_road(rt: Runtime, device: Device, ds: DeviceState) -> None:
    """Queue a background lookup if the current position has no resolved road."""
    if not rt.should_run_live_matching():
        ds.road_wanted = None
        return
    if device.last_lat is None or device.last_lon is None:
        return
    if device.last_place_name or (
        ds.road_checked and _moved_m(device, (ds.road_lat, ds.road_lon)) <= ROAD_LOOKUP_MOVE_M
    ):
        ds.road_wanted = None
        return
    if time.monotonic() < ds.road_retry_at:
        return
    if ds.road_wanted is None or _moved_m(device, ds.road_wanted) > ROAD_LOOKUP_MOVE_M:
        ds.road_wanted = (device.last_lat, device.last_lon)
    task = rt.road_tasks.get(device.id)
    if task is None or task.done():
        rt.road_tasks[device.id] = asyncio.create_task(
            _lookup_loop(rt, device.id, ds), name=f"road-lookup-{device.id}"
        )


async def _lookup_loop(rt: Runtime, device_id: int, ds: DeviceState) -> None:
    """Resolve ``ds.road_wanted`` until it is satisfied, superseded or fails."""
    try:
        while ds.road_wanted is not None:
            wanted = ds.road_wanted
            name = await rt.matching.locate_road(*wanted, rt.options_for(device_id))
            if await _apply(rt, device_id, ds, wanted, name):
                await rt.broadcast()
                await rt.publish_live(device_id)
    except Exception as exc:
        log.warning("road lookup failed for device %s: %s", device_id, exc)
        ds.road_wanted = None
        ds.road_retry_at = time.monotonic() + ROAD_RETRY_S


async def _apply(
    rt: Runtime, device_id: int, ds: DeviceState, wanted: tuple[float, float], name: str | None
) -> bool:
    """Store a lookup result unless the device moved on; True when the name changed."""
    async with rt.ingest_lock:
        if rt.device_states.get(device_id) is not ds:
            ds.road_wanted = None  # deleted (the id may already belong to a new device)
            return False
        if ds.road_wanted != wanted:
            return False
        async with rt.session_factory() as session:
            device = await get_device(session, device_id)
            if device is None:
                ds.road_wanted = None
                return False
            changed = device.last_road_name != name
            device.last_road_name = name
            await session.commit()
        ds.road_lat, ds.road_lon = wanted
        ds.road_checked = True
        ds.road_wanted = None
        return changed
