"""Walks and drives through ingestion, storage, matching and Home Assistant. Synthetic only."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from backend import ha, matching
from backend.models import Device, RawPoint, Trip
from backend.pipeline import ingest_points
from backend.security import hash_token
from backend.worker import process_trip
from tests.fakes import fakeha
from tests.test_matching_contract import _options

T0 = 1797287000
M = 1 / 111195.0
LAT, LON = 57.70, -3.322  # far from the zones in tests.fakes.fakeha


def fix(t, north, activity, speed=None):
    return {
        "ts_utc": T0 + t, "lat": LAT + north * M, "lon": LON, "accuracy_m": 8.0, "speed_mps": speed,
        "bearing_deg": None, "altitude_m": None, "activity": activity, "battery_pct": None,
        "is_charging": None,
    }


def walk(t, frm, seconds, pace=1.4):
    return [fix(t + i, frm + pace * i, "walking", pace if i % 18 == 0 else None) for i in range(0, seconds + 1, 6)]


def drive(t, frm, seconds, speed=10.0):
    return [fix(t + i, frm + speed * i, "driving", speed) for i in range(seconds + 1)]


def still(t, at, seconds):
    return [fix(t + i, at, "stationary", 0.0) for i in range(0, seconds + 1, 10)]


class Rig:
    def __init__(self, rt, device_id):
        self.rt, self.device_id = rt, device_id
        self.match_options: list[dict] = []

    async def send(self, *groups):
        async with self.rt.session_factory() as session:
            device = await session.get(Device, self.device_id)
        return await ingest_points(self.rt, device, [p for g in groups for p in g])

    async def live(self):
        return (await self.rt.build_snapshot())["devices"][0]

    async def trips(self):
        async with self.rt.session_factory() as session:
            return list((await session.execute(select(Trip).order_by(Trip.id))).scalars())

    async def times(self, trip_id):
        """Seconds since T0 of the fixes that belong to a trip."""
        async with self.rt.session_factory() as session:
            rows = await session.execute(
                select(RawPoint.ts_utc).where(RawPoint.trip_id == trip_id).order_by(RawPoint.ts_utc)
            )
            return [ts - T0 for ts in rows.scalars()]

    async def work(self):
        """Run the queued matching jobs, as the worker would."""
        while not self.rt.trip_queue.empty():
            await process_trip(self.rt, (await self.rt.trip_queue.get())["trip_id"])


@pytest.fixture()
async def rig(runtime, monkeypatch):
    async with runtime.session_factory() as session:
        device = Device(name="Synthetic", token_hash=hash_token("t"), state="PARKED")
        session.add(device)
        await session.commit()
        rig = Rig(runtime, device.id)
    real = {name: getattr(runtime.matching, name) for name in ("live_match", "match_trip")}

    def spy(name):
        async def call(points, options):
            rig.match_options.append({"call": name, "travel_mode": options.get("travel_mode")})
            result = await real[name](points, options)
            if name == "match_trip" and options.get("travel_mode"):
                result["trip"]["travel_mode"] = options["travel_mode"]  # as the real matcher does
            return result

        return call

    for name in real:
        monkeypatch.setattr(runtime.matching, name, spy(name))
    fakeha.calls["published"].clear()
    fakeha.calls["events"].clear()
    return rig


async def test_walk_is_shown_and_stored_as_a_walk(rig):
    await rig.send(walk(0, 0, 300))
    device = await rig.live()
    assert (device["state"], device["travel_mode"]) == ("MOVING", "pedestrian")
    trip, = await rig.trips()
    assert (trip.travel_mode, trip.status) == ("pedestrian", "active")
    assert trip.started_at - T0 <= 24
    assert await rig.times(trip.id) == list(range(trip.started_at - T0, 301, 6))
    assert {o["travel_mode"] for o in rig.match_options} == {"pedestrian"}
    published = fakeha.calls["published"][-1]["device"]
    assert published["travel_mode"] == "pedestrian"
    started, = [e["data"] for e in fakeha.calls["events"] if e["name"] == "whereabouts_trip_started"]
    assert (started["trip_id"], started["travel_mode"]) == (trip.id, "pedestrian")


async def test_drive_is_still_a_drive(rig):
    await rig.send(drive(0, 0, 60))
    device = await rig.live()
    assert (device["state"], device["travel_mode"]) == ("MOVING", "auto")
    assert {o["travel_mode"] for o in rig.match_options} == {None}  # the matcher decides
    assert device["speed_limit_mph"] == 60


async def test_drive_walk_drive_in_one_batch(rig):
    """A phone that reports every five minutes sends all of this at once."""
    await rig.send(
        drive(0, 0, 60), still(61, 600, 10), walk(80, 600, 200), still(285, 880, 10), drive(300, 880, 60)
    )
    first, second, third = await rig.trips()
    assert [t.travel_mode for t in (first, second, third)] == ["auto", "pedestrian", "auto"]
    assert [t.status for t in (first, second, third)] == ["finalising", "finalising", "active"]
    assert first.ended_at - T0 == 60
    assert first.ended_at <= second.started_at < second.ended_at <= third.started_at
    by_trip = [await rig.times(t.id) for t in (first, second, third)]
    assert all(by_trip)
    assert by_trip[0][-1] < by_trip[1][0] and by_trip[1][-1] < by_trip[2][0]
    assert by_trip[1][0] == second.started_at - T0 and by_trip[2][-1] == 360
    events = [e["data"] for e in fakeha.calls["events"] if e["name"] == "whereabouts_trip_started"]
    assert [(e["trip_id"], e["travel_mode"]) for e in events] == [
        (first.id, "auto"), (second.id, "pedestrian"), (third.id, "auto")
    ]

    # Matching the two finished trips must not stop the one in progress.
    await rig.work()
    device = await rig.live()
    assert (device["state"], device["travel_mode"]) == ("MOVING", "auto")
    first, second, third = await rig.trips()
    assert [t.status for t in (first, second, third)] == ["completed", "completed", "active"]
    assert [t.travel_mode for t in (first, second)] == ["auto", "pedestrian"]
    assert [o["travel_mode"] for o in rig.match_options if o["call"] == "match_trip"] == [None, "pedestrian"]
    # What the worker told Home Assistant is about the current drive, not the finished walk.
    assert fakeha.calls["published"][-1]["device"]["travel_mode"] == "auto"


async def test_walk_ends_and_nothing_is_in_progress(rig):
    await rig.send(walk(0, 0, 300), still(310, 420, 240))
    trip, = await rig.trips()
    assert trip.status == "finalising" and 280 <= trip.ended_at - T0 <= 310
    await rig.work()
    device = await rig.live()
    assert (device["state"], device["travel_mode"]) == ("PARKED", None)
    ended, = [e["data"] for e in fakeha.calls["events"] if e["name"] == "whereabouts_trip_ended"]
    assert ended["travel_mode"] == "pedestrian"


async def test_restart_during_a_walk(rig):
    await rig.send(walk(0, 0, 200))
    rig.rt.device_states.clear()
    await rig.send(walk(206, 288, 200))
    trip, = await rig.trips()
    device = await rig.live()
    assert (trip.status, device["state"], device["travel_mode"]) == ("active", "MOVING", "pedestrian")
    assert (await rig.times(trip.id))[-1] == 404


async def test_restart_during_a_drive(rig):
    await rig.send(drive(0, 0, 60))
    rig.rt.device_states.clear()
    await rig.send(drive(61, 610, 60))
    trip, = await rig.trips()
    assert (trip.status, trip.travel_mode) == ("active", "auto")


async def test_new_trip_while_the_last_one_is_being_matched(rig):
    await rig.send(drive(0, 0, 60), still(61, 600, 250))
    first, = await rig.trips()
    assert (await rig.live())["state"] == "FINALISING"
    await rig.send(walk(320, 600, 200))  # matching is slow: the job is still queued
    _, second = await rig.trips()
    assert (second.travel_mode, (await rig.live())["state"]) == ("pedestrian", "MOVING")
    assert (await rig.times(second.id))[0] == second.started_at - T0 >= 320
    await rig.work()
    device = await rig.live()
    assert (device["state"], device["travel_mode"]) == ("MOVING", "pedestrian")
    first, second = await rig.trips()
    assert (first.status, first.ended_at - T0, second.status) == ("completed", 60, "active")


async def test_car_speed_and_limit_do_not_linger_over_a_walk(rig):
    await rig.send(drive(0, 0, 60))
    assert (await rig.live())["last_speed_mph"] > 20
    rig.rt.matching.live_match = _no_match  # nothing to overwrite the limit with
    await rig.send(walk(70, 600, 210))  # ends on a fix without a speed
    device = await rig.live()
    assert device["travel_mode"] == "pedestrian"
    assert (device["last_speed_mph"], device["speed_limit_mph"]) == (None, None)


async def _no_match(points, options):
    return {}


async def test_ride_replaces_drive_when_the_phone_changes_its_mind(rig):
    await rig.send(drive(0, 0, 20, 6.0))
    assert (await rig.live())["speed_limit_mph"] == 60
    rig.rt.matching.live_match = _no_match
    await rig.send([fix(21 + i, 126 + 6 * i, "cycling", 6.0) for i in range(80)])
    trip, = await rig.trips()
    device = await rig.live()
    assert (trip.travel_mode, device["travel_mode"], device["speed_limit_mph"]) == ("bicycle", "bicycle", None)


async def test_trip_places_come_from_where_it_began_and_ended(rig):
    """Both trips change over in the car park, but that only shows 100 m further on."""
    rig.rt.zones = [{"name": "Car park", "lat": LAT + 600 * M, "lon": LON, "radius_m": 60}]
    await rig.send(drive(0, 0, 60), still(61, 600, 10), walk(80, 600, 300), still(390, 1020, 240))
    first, second = await rig.trips()
    assert (first.start_place, first.end_place) == (None, "Car park")
    assert (second.start_place, second.end_place) == ("Car park", None)


async def test_walking_into_a_zone_reaches_home_assistant(rig):
    rig.rt.zones = [{"name": "School", "lat": LAT + 420 * M, "lon": LON, "radius_m": 60}]
    await rig.send(walk(0, 0, 200))
    assert ha._tracker_state(fakeha.calls["published"][-1]["device"]) == "not_home"
    await rig.send(walk(206, 288, 94))
    assert (await rig.live())["state"] == "MOVING"
    assert ha._tracker_state(fakeha.calls["published"][-1]["device"]) == "School"


# ------------------------------------------------------------------ Home Assistant
@pytest.mark.parametrize("state,mode,place,want", [
    ("PARKED", None, "School", "School"),
    ("MOVING", "auto", "School", "not_home"),  # only driving through
    ("MOVING", None, "School", "not_home"),
    ("MOVING", "bicycle", "School", "not_home"),
    ("MOVING", "pedestrian", "School", "School"),
    ("DWELL_PENDING", "pedestrian", "Home", "home"),
    ("MOVING", "pedestrian", None, "not_home"),
])
def test_tracker_state(state, mode, place, want):
    assert ha._tracker_state({"state": state, "travel_mode": mode, "last_place_name": place}) == want


def test_tracker_attributes_name_the_travel_mode():
    assert ha._tracker_attributes({"travel_mode": "pedestrian"})["travel_mode"] == "pedestrian"
    assert "travel_mode" not in ha._tracker_attributes({"travel_mode": None})


# ------------------------------------------------------------------ the real matcher
def _fast_points():
    """40 mph on a 30 mph road, with one hard stop."""
    speeds = [18.0] * 30 + [2.0] * 5
    out, north = [], 0.0
    for i, speed in enumerate(speeds):
        north += speed
        out.append({**fix(i, north, "driving", speed), "bearing_deg": 0.0})
    return out


@pytest.mark.parametrize("mode", ["pedestrian", "bicycle"])
async def test_road_rules_do_not_apply_on_foot_or_by_bike(mode):
    drive_result = await matching.match_trip(_fast_points(), _options())
    assert drive_result["events"] and drive_result["points"][5]["speed_limit_mph"] == 30  # control
    result = await matching.match_trip(_fast_points(), {**_options(), "travel_mode": mode})
    assert result["trip"]["travel_mode"] == mode
    assert result["events"] == []
    assert {p["speed_limit_mph"] for p in result["points"]} == {None}
    assert (await matching.live_match(_fast_points(), _options()))["speed_limit_mph"] == 30
    live = await matching.live_match(_fast_points(), {**_options(), "travel_mode": mode})
    assert live["speed_limit_mph"] is None
