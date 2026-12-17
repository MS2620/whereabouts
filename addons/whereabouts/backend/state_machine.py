"""Trip segmentation state machine (plan p9) for drives, rides and walks.

Drives and rides are judged by speed:
  start         > 80 m moved since the last report at > 2.0 m/s, or within the last minute
                when faster than on foot; sooner when labelled automotive
  -> DWELL      slower than 0.8 m/s, or on foot, for > 45 s
  DWELL ->      resumes after > 50 m or > 2.0 m/s, unless on foot
  end           stopped for trip_dwell_seconds (zone_dwell_seconds inside a HA zone)
Walks are judged by distance, because most fixes on foot carry no speed:
  start         100 m covered within 3 minutes, over at least 45 s and 3 fixes,
                and not all inside one zone: walking about at school is being at school
  -> DWELL      no progress for 90 s; progress resumes the walk
  end           no progress for trip_dwell_seconds (zone_dwell_seconds inside a HA zone)
Walking away from the car ends the drive, and driving off ends the walk.
FINALISING -> PARKED is driven by the worker; a new trip may start before that.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .geo import haversine_m
from .prefilter import is_automotive
from .travel_mode import AUTO, FOOT_MAX_MPS, PEDESTRIAN, point_mode

PARKED = "PARKED"
MOVING = "MOVING"
DWELL_PENDING = "DWELL_PENDING"
FINALISING = "FINALISING"

START_DISPLACEMENT_M = 80.0
START_SPEED_MPS = 2.0
STOP_SPEED_MPS = 0.8
STOP_DWELL_START_S = 45
RESUME_DISPLACEMENT_M = 50.0
RESUME_SPEED_MPS = 2.0
BACKDATE_WINDOW_S = 60

WALK_DISTANCE_M = 100.0
WALK_WINDOW_S = 180
WALK_MIN_S = 45
WALK_MIN_FIXES = 3
PLACE_RADIUS_M = 250.0  # a larger zone is an area to walk in, not a place to be
STAY_RADIUS_M = 30.0  # moving less than this is pottering about or GPS wander
WALK_PAUSE_S = 90
WALK_MIN_PACE_MPS = 0.25  # slower than this over a gap is not a continued walk
RUN_GAP_S = 120
RELABEL_S = 45


@dataclass
class WheelsRun:
    """Latest stretch of fixes that agree the device is in a vehicle or on a bike."""

    mode: str  # auto | bicycle
    since: int  # time and position of its first fix
    lat: float
    lon: float
    last_ts: int
    fast: bool = False  # has a fix quicker than anyone moves on foot


@dataclass
class _Fix:
    ts: int
    lat: float
    lon: float
    speed: float  # unknown counts as 0, as the drive rules expect
    activity: str | None
    evidence: str | None  # see travel_mode.point_mode


@dataclass
class DeviceState:
    device_id: int
    state: str = PARKED
    active_trip_id: int | None = None
    anchor_lat: float | None = None
    anchor_lon: float | None = None
    park_anchor_lat: float | None = None
    park_anchor_lon: float | None = None
    slow_since: int | None = None
    last_moving_ts: int | None = None
    last_valid_ts: int | None = None
    mode: str | None = None  # travel mode of the active trip
    wheels: WheelsRun | None = None
    foot_points: list[tuple[int, float, float]] = field(default_factory=list)  # recent, on foot
    # Where ``Device.last_road_name`` was resolved (see backend.roads). ``road_checked``
    # means no further lookup is needed while the device stays near that position.
    road_lat: float | None = None
    road_lon: float | None = None
    road_checked: bool = False
    road_wanted: tuple[float, float] | None = None  # position awaiting a lookup
    road_retry_at: float = 0.0  # monotonic clock; backoff after a failed lookup
    # Parked anchor points kept for start backdating (ts, lat, lon).
    park_points: list[tuple[int, float, float]] = field(default_factory=list)

    @property
    def park_anchor(self) -> tuple[float, float] | None:
        if self.park_anchor_lat is None or self.park_anchor_lon is None:
            return None
        return (self.park_anchor_lat, self.park_anchor_lon)

    def remember_park_point(self, ts: int, lat: float, lon: float) -> None:
        self.park_points.append((ts, lat, lon))
        cutoff = ts - BACKDATE_WINDOW_S
        self.park_points = [p for p in self.park_points if p[0] >= cutoff]


@dataclass
class Transition:
    kind: str  # trip_started | trip_finalising | trip_resumed | mode_changed
    device_id: int
    trip_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _in_zone(zone: dict[str, Any], lat: float, lon: float) -> bool:
    zlat, zlon = zone.get("lat"), zone.get("lon")
    if zlat is None or zlon is None:
        return False
    return haversine_m(float(zlat), float(zlon), lat, lon) <= float(zone.get("radius_m") or 100.0)


def _note_evidence(ds: DeviceState, fix: _Fix, known_speed: float | None) -> None:
    if fix.evidence is None:
        return
    if fix.evidence == PEDESTRIAN:
        ds.wheels = None
        if ds.mode != PEDESTRIAN or ds.state not in (MOVING, DWELL_PENDING):
            ds.foot_points.append((fix.ts, fix.lat, fix.lon))
            cutoff = fix.ts - WALK_WINDOW_S
            ds.foot_points = [p for p in ds.foot_points if p[0] >= cutoff]
        return
    ds.foot_points = []
    run = ds.wheels
    if run is None or run.mode != fix.evidence or fix.ts - run.last_ts > RUN_GAP_S:
        run = ds.wheels = WheelsRun(fix.evidence, fix.ts, fix.lat, fix.lon, fix.ts)
    run.last_ts = fix.ts
    if known_speed is not None and known_speed > FOOT_MAX_MPS:
        run.fast = True


def _on_foot(ds: DeviceState, fix: _Fix) -> bool:
    """Labelled on foot, or unlabelled soon after such a fix and no faster than a run.

    Phones drop the label for seconds at a time, e.g. while someone gets out of the car.
    """
    if fix.evidence is not None:
        return fix.evidence == PEDESTRIAN
    recent = bool(ds.foot_points) and fix.ts - ds.foot_points[-1][0] <= RUN_GAP_S
    return recent and fix.speed <= FOOT_MAX_MPS


def _on_foot_pace(since: tuple[int, float, float], fix: _Fix) -> bool:
    """Whether the distance since then was possible on foot, allowing for GPS wander."""
    ts, lat, lon = since
    return haversine_m(lat, lon, fix.lat, fix.lon) <= FOOT_MAX_MPS * (fix.ts - ts) + STAY_RADIUS_M


def _walk_start(
    ds: DeviceState, fix: _Fix, zones: list[dict[str, Any]]
) -> tuple[int, float, float] | None:
    """When and where the current walk set off, once it is far enough to be one."""
    _, lat, lon = ds.foot_points[0]
    if haversine_m(lat, lon, fix.lat, fix.lon) < WALK_DISTANCE_M:
        return None
    left = max(
        i for i, p in enumerate(ds.foot_points) if haversine_m(lat, lon, p[1], p[2]) <= STAY_RADIUS_M
    )
    start = ds.foot_points[left]
    if fix.ts - start[0] < WALK_MIN_S or len(ds.foot_points) - left < WALK_MIN_FIXES:
        return None
    if not _on_foot_pace(start, fix):
        return None
    for zone in zones:
        if (
            float(zone.get("radius_m") or 100.0) <= PLACE_RADIUS_M
            and _in_zone(zone, start[1], start[2])
            and _in_zone(zone, fix.lat, fix.lon)
        ):
            return None
    return start


def _set_anchor(ds: DeviceState, fix: _Fix) -> None:
    ds.anchor_lat, ds.anchor_lon = fix.lat, fix.lon


def _begin(
    ds: DeviceState, fix: _Fix, mode: str, start: tuple[int, float, float], **extra: Any
) -> Transition:
    ds.state = MOVING
    ds.mode = mode
    ds.slow_since = None
    ds.last_moving_ts = fix.ts
    _set_anchor(ds, fix)
    ds.foot_points = []
    if mode == PEDESTRIAN:
        ds.wheels = None
    return Transition(
        kind="trip_started",
        device_id=ds.device_id,
        extra={"started_at": start[0], "start_lat": start[1], "start_lon": start[2], "mode": mode, **extra},
    )


def _finalise(ds: DeviceState, fix: _Fix, ended_at: int, lat: float, lon: float) -> Transition:
    ds.state = FINALISING
    # The next trip is measured from here, even if it starts before matching is done.
    ds.park_anchor_lat, ds.park_anchor_lon = fix.lat, fix.lon
    ds.park_points = []
    ds.foot_points = []
    ds.wheels = None
    return Transition(
        kind="trip_finalising",
        device_id=ds.device_id,
        trip_id=ds.active_trip_id,
        extra={"ended_at": ended_at, "end_lat": lat, "end_lon": lon},
    )


def _switch(ds: DeviceState, fix: _Fix, mode: str, start: tuple[int, float, float]) -> list[Transition]:
    """End the active trip where the next one starts."""
    transitions = []
    if ds.active_trip_id is not None:
        ended_at = start[0] if ds.last_moving_ts is None else min(ds.last_moving_ts, start[0])
        transitions.append(
            Transition(
                kind="trip_finalising",
                device_id=ds.device_id,
                trip_id=ds.active_trip_id,
                extra={"ended_at": ended_at, "end_lat": start[1], "end_lon": start[2]},
            )
        )
    ds.active_trip_id = None
    transitions.append(_begin(ds, fix, mode, start))
    return transitions


def _step_idle(ds: DeviceState, fix: _Fix, zones: list[dict[str, Any]]) -> list[Transition]:
    """PARKED, or FINALISING while the last trip is still being matched."""
    if ds.park_anchor is None:
        ds.park_anchor_lat, ds.park_anchor_lon = fix.lat, fix.lon
    if _on_foot(ds, fix):
        ds.park_points = []  # the walk to the car is not part of the drive
        start = _walk_start(ds, fix, zones)
        return [_begin(ds, fix, PEDESTRIAN, start)] if start else []

    ds.remember_park_point(fix.ts, fix.lat, fix.lon)
    from_anchor = haversine_m(ds.park_anchor[0], ds.park_anchor[1], fix.lat, fix.lon)
    from_prev = (
        haversine_m(ds.park_points[-2][1], ds.park_points[-2][2], fix.lat, fix.lon)
        if len(ds.park_points) >= 2
        else from_anchor
    )
    # The anchor follows a phone that is not on a trip yet, so one that reports every few
    # seconds never gets far from it, however fast it goes.
    in_last_minute = max(haversine_m(lat, lon, fix.lat, fix.lon) for _, lat, lon in ds.park_points)
    automotive = is_automotive(fix.activity)
    started = (
        (
            max(from_anchor, from_prev) > START_DISPLACEMENT_M
            and (fix.speed > START_SPEED_MPS or automotive)
        )
        or (in_last_minute > START_DISPLACEMENT_M and fix.speed > FOOT_MAX_MPS)
        or (automotive and from_anchor > 30.0)
    )
    if not started:
        return []
    # Backdate to the oldest parked point of the last minute (leaving the driveway).
    backdate = [p for p in ds.park_points if p[0] >= fix.ts - BACKDATE_WINDOW_S]
    run = ds.wheels
    mode = run.mode if run is not None and fix.ts - run.last_ts <= RUN_GAP_S else AUTO
    return [_begin(ds, fix, mode, backdate[0], anchor_points=backdate)]


def _step_drive(
    ds: DeviceState, fix: _Fix, dwell_limit: int, zones: list[dict[str, Any]]
) -> list[Transition]:
    """An active drive or ride."""
    on_foot = _on_foot(ds, fix)
    if on_foot:
        start = _walk_start(ds, fix, zones)
        if start:
            return _switch(ds, fix, PEDESTRIAN, start)

    transitions = []
    run = ds.wheels
    if run is not None and run.mode != (ds.mode or AUTO) and run.last_ts - run.since >= RELABEL_S:
        ds.mode = run.mode
        transitions.append(
            Transition("mode_changed", ds.device_id, ds.active_trip_id, {"mode": run.mode})
        )

    if ds.state == MOVING:
        if fix.speed >= STOP_SPEED_MPS and not on_foot:
            ds.last_moving_ts = fix.ts
            ds.slow_since = None
        elif ds.slow_since is None:
            ds.slow_since = fix.ts
        if ds.slow_since is not None and fix.ts - ds.slow_since > STOP_DWELL_START_S:
            ds.state = DWELL_PENDING
        _set_anchor(ds, fix)
        return transitions

    moved = (
        haversine_m(ds.anchor_lat, ds.anchor_lon, fix.lat, fix.lon)
        if ds.anchor_lat is not None and ds.anchor_lon is not None
        else 0.0
    )
    if not on_foot and (moved > RESUME_DISPLACEMENT_M or fix.speed > RESUME_SPEED_MPS):
        ds.state = MOVING
        ds.slow_since = None
        ds.last_moving_ts = fix.ts
        _set_anchor(ds, fix)
        transitions.append(Transition("trip_resumed", ds.device_id, ds.active_trip_id))
        return transitions
    if on_foot:
        _set_anchor(ds, fix)  # someone standing away from the car is not the car moving
    dwell = fix.ts - (ds.slow_since if ds.slow_since is not None else fix.ts)
    if dwell >= dwell_limit and ds.active_trip_id is not None:
        # End trimming: last moving point before the dwell began.
        transitions.append(_finalise(ds, fix, ds.last_moving_ts or fix.ts, fix.lat, fix.lon))
    return transitions


def _step_walk(ds: DeviceState, fix: _Fix, dwell_limit: int) -> list[Transition]:
    if ds.last_moving_ts is None or ds.anchor_lat is None or ds.anchor_lon is None:
        ds.last_moving_ts = fix.ts  # first fix after a restart
        _set_anchor(ds, fix)
    last = (ds.last_moving_ts, ds.anchor_lat, ds.anchor_lon)  # last progress on foot
    moved = haversine_m(last[1], last[2], fix.lat, fix.lon)
    idle = fix.ts - last[0]
    run = ds.wheels
    riding = run is not None and run.fast
    if riding and haversine_m(run.lat, run.lon, fix.lat, fix.lon) > START_DISPLACEMENT_M:
        start = (run.since, run.lat, run.lon)
        if idle <= dwell_limit and haversine_m(last[1], last[2], run.lat, run.lon) > STAY_RADIUS_M:
            start = last  # already rolling before the first fix that says so
        return _switch(ds, fix, run.mode, start)

    # Distance covered by car is not progress on foot, e.g. after hours without a fix.
    if (
        not riding
        and moved > STAY_RADIUS_M
        and moved >= WALK_MIN_PACE_MPS * idle
        and _on_foot_pace(last, fix)
    ):
        resumed = ds.state == DWELL_PENDING
        ds.state = MOVING
        ds.slow_since = None
        ds.last_moving_ts = fix.ts
        _set_anchor(ds, fix)
        return [Transition("trip_resumed", ds.device_id, ds.active_trip_id)] if resumed else []
    if idle >= dwell_limit and ds.active_trip_id is not None:
        return [_finalise(ds, fix, *last)]
    if idle > WALK_PAUSE_S:
        ds.state = DWELL_PENDING
        ds.slow_since = last[0]
    return []


def step(
    ds: DeviceState,
    point: dict[str, Any],
    *,
    trip_dwell_seconds: int = 180,
    zone_dwell_seconds: int = 90,
    active_trip_id: int | None = None,
    zones: list[dict[str, Any]] | None = None,
) -> list[Transition]:
    """Advance the state machine with one valid point (chronological order).

    Returns transitions that the caller must act on, in order: one fix can end a trip and
    start the next. The caller is responsible for creating the Trip row and then stamping
    `ds.active_trip_id`.
    """
    known_speed = point.get("speed_mps")
    known_speed = float(known_speed) if known_speed is not None else None
    activity = point.get("activity")
    fix = _Fix(
        ts=int(point["ts_utc"]),
        lat=float(point["lat"]),
        lon=float(point["lon"]),
        speed=known_speed or 0.0,
        activity=activity,
        evidence=point_mode(activity, known_speed),
    )
    if ds.active_trip_id is None and active_trip_id is not None:
        ds.active_trip_id = active_trip_id
    if ds.last_valid_ts is None or fix.ts > ds.last_valid_ts:
        ds.last_valid_ts = fix.ts

    zones = zones or []
    _note_evidence(ds, fix, known_speed)
    if ds.state not in (MOVING, DWELL_PENDING):
        return _step_idle(ds, fix, zones)
    in_zone = any(_in_zone(zone, fix.lat, fix.lon) for zone in zones)
    dwell_limit = zone_dwell_seconds if in_zone else trip_dwell_seconds
    if ds.mode == PEDESTRIAN:
        return _step_walk(ds, fix, dwell_limit)
    return _step_drive(ds, fix, dwell_limit, zones)
