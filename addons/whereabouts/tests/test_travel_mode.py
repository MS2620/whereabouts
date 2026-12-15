"""Telling walks, rides and drives apart, on made-up positions along one line.

Distances are metres north of a fixed point. The patterns follow what iPhones send: one fix
about every 6 s on foot, two thirds of them without a speed, and one per second by car.
"""
from __future__ import annotations

import random

import pytest

from backend.state_machine import DWELL_PENDING, FINALISING, MOVING, PARKED, DeviceState, step
from backend.travel_mode import point_mode

T0 = 1797287000
M = 1 / 111195.0
LAT, LON = 57.655, -3.322


def fix(t, north, activity, speed=None):
    return {"ts_utc": T0 + int(t), "lat": LAT + north * M, "lon": LON, "speed_mps": speed, "activity": activity}


def walk(t, frm, to, pace=1.4, every=6, speeds=True, label="walking"):
    """Fixes from `frm` to `to` metres; two of three have no speed."""
    out, sign, n = [], (1 if to >= frm else -1), 0
    while True:
        dist = pace * every * n
        pos = frm + sign * dist
        done = (pos - to) * sign >= 0
        out.append(fix(t + every * n, to if done else pos, label, pace if speeds and n % 3 == 0 else None))
        if done:
            return out
        n += 1


def drive(t, frm, seconds, speed=10.0, label="driving"):
    return [fix(t + i, frm + speed * i, label, speed) for i in range(seconds + 1)]


def still(t, at, seconds, label="stationary", every=10, speed=0.0):
    return [fix(t + i, at, label, speed) for i in range(0, seconds + 1, every)]


class Run:
    """Feeds fixes the way the pipeline does: a new trip id per start."""

    def __init__(self, **kw):
        self.ds = DeviceState(device_id=1, **kw)
        self.zones = []
        self.log = []
        self.next_id = 100

    def feed(self, *groups):
        new = []
        for group in groups:
            for p in group if isinstance(group, list) else [group]:
                for tr in step(self.ds, p, active_trip_id=self.ds.active_trip_id, zones=self.zones):
                    if tr.kind == "trip_started":
                        self.ds.active_trip_id = self.next_id
                        self.next_id += 1
                    new.append((tr, p["ts_utc"] - T0))
        self.log += new
        return [tr for tr, _ in new]

    def kinds(self):
        return [tr.kind for tr, _ in self.log]


def last_t(fixes):
    return fixes[-1]["ts_utc"] - T0


def last_n(fixes):
    return (fixes[-1]["lat"] - LAT) / M


def driving_car(run, t=0, frm=0):
    """Park, then drive 60 s at 10 m/s. Returns (last time, last position)."""
    d = drive(t, frm, 60)
    run.feed(d)
    assert run.ds.state == MOVING and run.ds.mode in ("auto", None)
    return last_t(d), last_n(d)


# ------------------------------------------------------------------ one fix
@pytest.mark.parametrize("activity,speed,want", [
    ("driving", None, "auto"), ("driving", 0.0, "auto"), ("Automotive", 1.3, "auto"),
    ("walking", None, "pedestrian"), ("walking", 0.0, "pedestrian"), ("walking", 4.5, "pedestrian"),
    ("walking", 4.6, None), ("walking", 7.0, None), ("walking", 7.1, "auto"),
    ("running", 3.0, "pedestrian"), ("RUNNING", 8.0, "auto"), ("on_foot", 1.0, "pedestrian"),
    ("cycling", None, "bicycle"), ("cycling", 14.0, "bicycle"), ("cycling", 14.1, "auto"),
    ("on_bicycle", 5.0, "bicycle"),
    ("stationary", None, None), ("stationary", 0.0, None), ("stationary", 7.0, None), ("stationary", 7.1, "auto"),
    (None, None, None), (None, 2.0, None), (None, 20.0, "auto"), ("", 1.0, None), ("unknown", 9.0, "auto"),
])
def test_point_mode(activity, speed, want):
    assert point_mode(activity, speed) == want


# ------------------------------------------------------------------ walks
@pytest.mark.parametrize("pace", [0.8, 1.0, 1.4, 2.0, 3.5])
def test_walk_starts_at_the_right_time(pace):
    run = Run()
    w = walk(0, 0, 400, pace=pace)
    run.feed(w)
    assert run.kinds() == ["trip_started"]
    tr, at = run.log[0]
    assert tr.extra["mode"] == "pedestrian" and run.ds.mode == "pedestrian" and run.ds.state == MOVING
    covered = next((p["lat"] - LAT) / M for p in w if p["ts_utc"] - T0 == at)
    assert covered >= 99.9
    started = tr.extra["started_at"] - T0
    near = [p["ts_utc"] - T0 for p in w if (p["lat"] - LAT) / M <= 30.01]
    assert abs(started - near[-1]) <= 6  # within one fix
    assert at - started >= 45


def test_walk_needs_distance():
    run = Run()
    for i in range(300):  # half an hour within 40 m
        run.feed(fix(i * 6, (i * 7) % 40, "walking", 1.2 if i % 3 == 0 else None))
    assert run.log == [] and run.ds.state == PARKED


def test_gps_jump_is_not_a_walk():
    run = Run()
    run.feed([fix(i * 6, 0, "walking") for i in range(20)])
    run.feed(fix(121, 140, "walking"), fix(127, 2, "walking"), fix(133, 1, "walking"))
    assert run.log == []


def test_pottering_then_leaving_is_not_backdated_to_the_pottering():
    run = Run()
    run.feed([fix(i * 6, (i * 5) % 20, "walking") for i in range(200)])
    w = walk(1200, 10, 400)
    run.feed(w)
    assert run.kinds() == ["trip_started"]
    tr, at = run.log[0]
    assert 0 <= at - (tr.extra["started_at"] - T0) <= 90
    assert tr.extra["started_at"] - T0 >= 1190


def test_walk_without_any_speed_keeps_going():
    run = Run()
    run.feed(walk(0, 0, 840, speeds=False))
    assert run.kinds() == ["trip_started"] and run.ds.state == MOVING


def test_slow_walk_with_children_keeps_going():
    run = Run()
    run.feed(walk(0, 0, 400, pace=0.7, speeds=False))
    assert run.kinds() == ["trip_started"] and run.ds.state == MOVING


@pytest.mark.parametrize("zone,limit", [(False, 180), (True, 90)])
@pytest.mark.parametrize("label", ["walking", "stationary"])
def test_walk_ends_when_they_stop(zone, limit, label):
    run = Run()
    w = walk(0, 0, 400)
    run.feed(w)
    if zone:
        run.zones = [{"lat": LAT + 400 * M, "lon": LON, "radius_m": 60}]
    end = last_t(w)
    run.feed([fix(end + i, 400 + (i % 3), label, None if label == "walking" else 0.0) for i in range(5, 400, 5)])
    ends = [(tr, at) for tr, at in run.log if tr.kind == "trip_finalising"]
    assert len(ends) == 1
    tr, at = ends[0]
    assert tr.trip_id == 100
    stopped_at = tr.extra["ended_at"] - T0
    assert end - 25 <= stopped_at <= end + 1  # the last real progress, within one 30 m stride
    assert limit <= at - stopped_at <= limit + 10
    assert abs((tr.extra["end_lat"] - LAT) / M - 400) <= 31
    assert run.ds.state in (FINALISING, PARKED)


def test_short_pause_does_not_end_the_walk():
    run = Run()
    w = walk(0, 0, 300)
    run.feed(w)
    t = last_t(w)
    run.feed(still(t + 5, 300, 120))
    assert run.ds.state == DWELL_PENDING
    run.feed(walk(t + 130, 300, 600))
    assert run.ds.state == MOVING and run.ds.mode == "pedestrian"
    assert run.kinds() == ["trip_started", "trip_resumed"]


def test_long_silence_ends_the_walk_where_it_was():
    run = Run()
    w = walk(0, 0, 400)
    run.feed(w)
    end = run.ds.last_moving_ts
    trs = run.feed(fix(last_t(w) + 2400, 435, "walking"))
    assert [t.kind for t in trs] == ["trip_finalising"] and trs[0].extra["ended_at"] == end


def test_hours_later_in_a_car_does_not_stretch_the_walk():
    run = Run()
    w = walk(0, 0, 400)
    run.feed(w)
    end = run.ds.last_moving_ts
    run.feed(drive(last_t(w) + 7200, 5000, 60))
    assert run.kinds() == ["trip_started", "trip_finalising", "trip_started"]
    assert run.log[1][0].extra["ended_at"] == end
    assert run.log[2][0].extra["mode"] == "auto"
    assert run.log[2][0].extra["started_at"] >= T0 + last_t(w) + 7200


# ------------------------------------------------------------------ changing over
def test_park_and_walk_away():
    run = Run()
    t, at = driving_car(run)
    run.feed(still(t + 1, at, 20))
    w = walk(t + 25, at, at + 300)
    run.feed(w)
    assert run.kinds() == ["trip_started", "trip_finalising", "trip_started"]
    end, start = run.log[1][0], run.log[2][0]
    assert end.trip_id == 100 and end.extra["ended_at"] == T0 + t
    assert start.extra["mode"] == "pedestrian"
    assert end.extra["ended_at"] <= start.extra["started_at"]
    assert (run.ds.state, run.ds.mode, run.ds.active_trip_id) == (MOVING, "pedestrian", 101)


def test_fuel_stop_stays_one_drive():
    run = Run()
    t, at = driving_car(run)
    run.feed([fix(t + 5 + i * 6, at + [0, 10, 25, 38, 30, 15][i % 6], "walking", 1.3 if i % 3 == 0 else None) for i in range(20)])
    assert run.ds.state == DWELL_PENDING
    run.feed(drive(t + 130, at, 60))
    assert run.kinds() == ["trip_started", "trip_resumed"]
    assert run.ds.state == MOVING and run.ds.mode == "auto"


def test_standing_away_from_the_car_is_not_the_car_moving():
    run = Run()
    t, at = driving_car(run)
    run.feed([fix(t + 5 + i * 6, at + min(70, i * 8), "walking") for i in range(45)])
    assert "trip_resumed" not in run.kinds()
    ends = [tr for tr, _ in run.log if tr.kind == "trip_finalising"]
    assert len(ends) == 1 and ends[0].extra["ended_at"] == T0 + t


def test_walk_to_the_car_and_drive_off():
    run = Run()
    w = walk(0, 0, 300)
    run.feed(w)
    t = last_t(w)
    run.feed(still(t + 5, 300, 25, label="driving"))
    d = drive(t + 40, 300, 60)
    run.feed(d)
    assert run.kinds() == ["trip_started", "trip_finalising", "trip_started"]
    end, start = run.log[1][0], run.log[2][0]
    assert end.trip_id == 100 and end.extra["ended_at"] <= T0 + t
    assert start.extra["mode"] == "auto"
    assert T0 + t + 5 <= start.extra["started_at"] <= T0 + t + 40
    assert run.ds.mode == "auto"


def test_mislabelled_driving_during_a_walk():
    run = Run()
    run.feed(walk(0, 0, 300))
    t = run.ds.last_valid_ts - T0
    run.feed(walk(t + 6, 300, 460, pace=1.3, label="driving"))
    assert run.kinds() == ["trip_started"] and run.ds.mode == "pedestrian" and run.ds.state == MOVING


def test_mislabelled_walking_during_a_drive():
    run = Run()
    t, at = driving_car(run)
    run.feed([fix(t + 1 + i, at + 3 * i, "walking", 3.0) for i in range(20)])
    run.feed(drive(t + 22, at + 60, 60))
    assert run.kinds() == ["trip_started"] and run.ds.state == MOVING and run.ds.mode == "auto"


def test_walking_label_at_car_speed_is_a_drive():
    run = Run()
    run.feed(drive(0, 0, 60, speed=12.0, label="walking"))
    assert run.kinds() == ["trip_started"] and run.ds.mode == "auto"


def test_sparse_walk_fixes_do_not_start_a_drive():
    run = Run()
    run.feed(fix(0, 0, "walking", 1.2), fix(120, 130, "walking", 2.4), fix(240, 0, "walking", 2.4))
    assert run.log == [] and run.ds.state == PARKED


# ------------------------------------------------------------------ zones
def about(t, seconds, lo=-60, hi=60, pace=1.4, every=6):
    """Walking up and down between two points."""
    out, span = [], hi - lo
    for i in range(0, seconds, every):
        d = (pace * i) % (2 * span)
        out.append(fix(t + i, lo + (d if d <= span else 2 * span - d), "walking", pace if i % 18 == 0 else None))
    return out


def test_walking_about_inside_one_place_is_being_there():
    run = Run()
    run.zones = [{"lat": LAT, "lon": LON, "radius_m": 120}]
    run.feed(about(0, 1200))
    assert run.log == [] and run.ds.state == PARKED
    run.feed(walk(1200, 0, 500))  # and then they leave
    assert run.kinds() == ["trip_started"] and run.ds.mode == "pedestrian"
    assert run.log[0][0].extra["started_at"] - T0 >= 1000


def test_walking_inside_a_large_area_is_a_walk():
    run = Run()
    run.zones = [{"lat": LAT, "lon": LON, "radius_m": 2000}]
    run.feed(walk(0, 0, 400))
    assert run.kinds() == ["trip_started"] and run.ds.mode == "pedestrian"


def test_parking_and_walking_to_the_door_inside_one_place():
    run = Run()
    t, at = driving_car(run)
    run.zones = [{"lat": LAT + at * M, "lon": LON, "radius_m": 130}]
    run.feed(walk(t + 5, at, at + 110))
    run.feed(still(t + 90, at + 110, 120))
    assert run.kinds() == ["trip_started", "trip_finalising"]
    assert run.log[1][0].extra["ended_at"] == T0 + t


# ------------------------------------------------- patterns seen on the real phones
def test_unlabelled_fixes_after_getting_out_are_not_the_car():
    run = Run()
    t, at = driving_car(run)
    run.feed([fix(t + 1 + i, at + i, None, 1.1) for i in range(13)])          # getting out
    out = t + 14
    run.feed([fix(out + i, at + 13 + i, "walking", 1.1) for i in range(50)])
    run.feed([fix(out + 50 + i, at + 60 + i, None, 2.5) for i in range(7)])    # label missing
    run.feed(still(out + 58, at + 66, 260))
    assert run.kinds() == ["trip_started", "trip_finalising"]
    assert run.log[1][0].extra["ended_at"] <= T0 + out


def test_unlabelled_brisk_steps_do_not_start_a_drive():
    run = Run()
    run.feed(still(0, 0, 60))
    run.feed(walk(70, 0, 70, every=2))
    t = run.ds.last_valid_ts - T0
    run.feed([fix(t + 1 + i, 72 + 2.5 * i, None, 2.5) for i in range(20)])
    assert [tr.extra["mode"] for tr, _ in run.log] == ["pedestrian"]


def test_drive_without_labels_or_speeds_after_a_walk():
    run = Run()
    w = walk(0, 0, 400)
    run.feed(w)
    t = last_t(w)
    run.feed([fix(t + 10 + i * 6, 400 + 80 * i, None) for i in range(9)])       # 13 m/s, says nothing
    run.feed(drive(t + 64, 1080, 60))
    assert run.kinds() == ["trip_started", "trip_finalising", "trip_started"]
    end, start = run.log[1][0], run.log[2][0]
    # Nothing says "car" yet, so one 80 m hop may still count as walking, not all 680 m.
    assert abs((end.extra["end_lat"] - LAT) / M - 400) <= 81
    assert end.extra["ended_at"] <= T0 + t + 16
    assert start.extra["mode"] == "auto"
    assert abs((start.extra["start_lat"] - LAT) / M - 400) <= 81  # from where the walk ended
    assert end.extra["ended_at"] <= start.extra["started_at"] <= T0 + t + 16


def test_car_without_speeds_labelled_walking_is_not_a_walk():
    run = Run()
    run.feed([fix(i * 6, 80 * i, "walking") for i in range(20)])
    assert "pedestrian" not in [tr.extra.get("mode") for tr, _ in run.log]


def test_drive_from_home_after_walking_to_the_car():
    run = Run()
    run.feed(still(0, 0, 60))
    run.feed(walk(70, 0, 40, every=2))
    t = run.ds.last_valid_ts - T0
    run.feed([fix(t + 10 + i, 40 + 2.5 * i, None, 2.5) for i in range(10)])      # rolling off the drive
    run.feed(drive(t + 21, 65, 60))
    assert run.kinds() == ["trip_started"] and run.log[0][0].extra["mode"] == "auto"
    assert run.log[0][0].extra["started_at"] - T0 <= t + 22


# ------------------------------------------------------------------ cycling
def test_bike_ride():
    run = Run()
    run.feed(drive(0, 0, 120, speed=5.0, label="cycling"))
    assert run.kinds() == ["trip_started"] and run.log[0][0].extra["mode"] == "bicycle"
    assert run.ds.mode == "bicycle"


def test_relabel_drive_to_ride():
    run = Run()
    t, at = driving_car(run)
    run.feed(drive(t + 1, at, 100, speed=6.0, label="cycling"))
    assert run.kinds() == ["trip_started", "mode_changed"]
    assert run.log[1][0].extra == {"mode": "bicycle"} and run.log[1][0].trip_id == 100
    assert run.ds.mode == "bicycle"


# ------------------------------------------------------------------ while matching
def finished_drive():
    run = Run()
    t, at = driving_car(run)
    run.feed(still(t + 1, at, 250))
    assert run.ds.state == FINALISING and run.kinds() == ["trip_started", "trip_finalising"]
    return run, t + 260, at


def test_walk_can_start_while_matching():
    run, t, at = finished_drive()
    run.feed(walk(t, at, at + 300))
    assert run.kinds()[2:] == ["trip_started"] and run.ds.mode == "pedestrian" and run.ds.state == MOVING


def test_drive_can_start_while_matching():
    run, t, at = finished_drive()
    run.feed(drive(t, at, 60))
    assert run.kinds()[2:] == ["trip_started"] and run.ds.mode == "auto" and run.ds.state == MOVING


def test_nothing_starts_while_matching_and_still():
    run, t, at = finished_drive()
    run.feed(still(t, at, 600))
    assert len(run.log) == 2 and run.ds.state == FINALISING


# ------------------------------------------------------------------ what other modules rely on
def test_fields_used_elsewhere_still_exist():
    ds = DeviceState(device_id=1)
    for name in ("road_lat", "road_lon", "road_checked", "road_wanted", "road_retry_at", "park_points",
                 "park_anchor_lat", "park_anchor_lon", "slow_since", "active_trip_id", "mode"):
        assert hasattr(ds, name), name


def test_restart_during_a_walk():
    run = Run(state=MOVING, active_trip_id=7)
    run.ds.mode = "pedestrian"
    run.feed(walk(0, 0, 300, speeds=False))
    assert run.log == [] and run.ds.state == MOVING


# ------------------------------------------------------------------ anything at all
@pytest.mark.parametrize("seed", range(40))
def test_random_days_keep_trips_consistent(seed):
    rnd = random.Random(seed)
    run, t, north = Run(), 0, 0.0
    labels = ["walking", "running", "driving", "cycling", "stationary", None]
    trips = {}
    while t < 4 * 3600:
        label, pace = rnd.choice(labels), rnd.choice([0, 0.5, 1.4, 3, 6, 12, 25])
        gap = rnd.choice([1, 1, 2, 6, 30, 400])
        blind = rnd.random() < 0.3
        if rnd.random() < 0.2:
            run.zones = [{"lat": LAT + north * M, "lon": LON, "radius_m": 100}]
        for _ in range(rnd.randint(1, 80)):
            t += gap
            north += pace * gap * rnd.choice([1, 1, 1, -1]) + rnd.gauss(0, 8)
            p = fix(t, north, label if rnd.random() < 0.9 else None, None if blind else max(0.0, pace + rnd.gauss(0, 0.5)))
            before = run.ds.active_trip_id
            for tr in run.feed(p):
                if tr.kind == "trip_started":
                    new = run.ds.active_trip_id
                    assert tr.extra["mode"] in ("auto", "bicycle", "pedestrian")
                    assert tr.extra["started_at"] <= p["ts_utc"]
                    assert all(x["end"] is not None and x["end"] <= tr.extra["started_at"] for x in trips.values())
                    trips[new] = {"start": tr.extra["started_at"], "end": None}
                elif tr.kind == "trip_finalising":
                    assert tr.trip_id == before and trips[before]["end"] is None
                    assert trips[before]["start"] <= tr.extra["ended_at"] <= p["ts_utc"]
                    trips[before]["end"] = tr.extra["ended_at"]
                else:
                    assert tr.trip_id == run.ds.active_trip_id
            active = run.ds.state in (MOVING, DWELL_PENDING)
            open_trips = [k for k, x in trips.items() if x["end"] is None]
            assert open_trips == ([run.ds.active_trip_id] if active else [])
            if run.ds.state == FINALISING and rnd.random() < 0.05:  # what the worker does
                run.ds.state, run.ds.active_trip_id, run.ds.slow_since, run.ds.park_points = PARKED, None, None, []
                run.ds.park_anchor_lat, run.ds.park_anchor_lon = p["lat"], p["lon"]
