"""Current road / place names on live snapshots, using synthetic positions only."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from backend import matching
from backend.models import Device
from backend.pipeline import ingest_points
from backend.security import hash_token

START = 1797287000
HOME = (57.648, -3.322)  # tests.fakes.fakeha zone, radius 100 m
OUT = (57.655, -3.322)  # outside every zone
M = 1 / 111195.0  # degrees of latitude per metre


def _fix(ts, pos, speed=0.0, activity="stationary", accuracy=6.0):
    return {
        "ts_utc": START + ts, "lat": pos[0], "lon": pos[1], "accuracy_m": accuracy,
        "speed_mps": speed, "bearing_deg": None, "altitude_m": None, "activity": activity,
        "battery_pct": None, "is_charging": None,
    }


def _north(pos, metres):
    return (pos[0] + metres * M, pos[1])


class Rig:
    """One device plus scripted matcher responses."""

    def __init__(self, rt, device_id, monkeypatch):
        self.rt, self.device_id = rt, device_id
        self.lookups: list[tuple[float, float]] = []
        self.locate_result: object = "High Street"
        self.match_result: object = "A96"
        self.gate: asyncio.Event | None = None
        monkeypatch.setattr(rt.matching, "locate_road", self._locate)
        monkeypatch.setattr(rt.matching, "live_match", self._match)

    async def _locate(self, lat, lon, options):
        self.lookups.append((lat, lon))
        result = self.locate_result
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(result, Exception):
            raise result
        return result

    async def _match(self, points, options):
        if isinstance(self.match_result, Exception):
            raise self.match_result
        return {
            "last_snapped_lat": points[-1]["lat"], "last_snapped_lon": points[-1]["lon"],
            "last_road_name": self.match_result, "trail": [],
        }

    async def send(self, *fixes, settle=True):
        async with self.rt.session_factory() as session:
            device = await session.get(Device, self.device_id)
        await ingest_points(self.rt, device, list(fixes))
        if settle:
            await self.settle()
        return await self.live()

    async def settle(self):
        await asyncio.gather(*self.rt.road_tasks.values())

    async def live(self):
        device = (await self.rt.build_snapshot())["devices"][0]
        return device["last_road_name"], device["last_place_name"]

    async def edit(self, **fields):
        async with self.rt.session_factory() as session:
            device = await session.get(Device, self.device_id)
            for key, value in fields.items():
                setattr(device, key, value)
            await session.commit()


@pytest.fixture()
async def rig(runtime, monkeypatch):
    async with runtime.session_factory() as session:
        device = Device(name="Synthetic", token_hash=hash_token("t"), state="PARKED")
        session.add(device)
        await session.commit()
        device_id = device.id
    return Rig(runtime, device_id, monkeypatch)


async def _drive(rig, start_ts=0, origin=OUT):
    """Start a trip; ends 200 m north of ``origin`` in MOVING."""
    return await rig.send(
        _fix(start_ts, origin),
        _fix(start_ts + 10, _north(origin, 100), 10.0, "automotive"),
        _fix(start_ts + 20, _north(origin, 200), 10.0, "automotive"),
    )


async def test_first_stationary_fix_outside_zone_gets_road_once(rig):
    assert await rig.send(_fix(0, OUT)) == ("High Street", None)
    for i in range(1, 6):  # heartbeats with GPS wander
        assert await rig.send(_fix(i * 60, _north(OUT, i * 3))) == ("High Street", None)
    assert len(rig.lookups) == 1


async def test_no_nearby_road_is_remembered(rig):
    rig.locate_result = None
    for i in range(3):
        assert await rig.send(_fix(i * 60, OUT)) == (None, None)
    assert len(rig.lookups) == 1


async def test_inside_zone_reports_place_without_lookup(rig):
    assert await rig.send(_fix(0, HOME)) == (None, "Home")
    assert rig.lookups == []


async def test_leaving_and_entering_zone_on_foot(rig):
    await rig.send(_fix(0, HOME))
    outside = _north(HOME, 130)
    assert await rig.send(_fix(120, outside, 1.2, "walking")) == ("High Street", None)
    # Back in through the boundary: the street is not where the person is any more.
    assert await rig.send(_fix(240, HOME, 1.2, "walking")) == (None, "Home")
    assert len(rig.lookups) == 1


async def test_entering_zone_discards_lookup_in_flight(rig):
    rig.gate = asyncio.Event()
    await rig.send(_fix(0, _north(HOME, 130)), settle=False)
    await asyncio.sleep(0)
    assert len(rig.lookups) == 1
    await rig.send(_fix(120, HOME, 1.2, "walking"), settle=False)
    rig.gate.set()
    await rig.settle()
    assert await rig.live() == (None, "Home")


async def test_ingestion_does_not_wait_for_lookup_and_newest_position_wins(rig):
    rig.gate = asyncio.Event()
    rig.locate_result = "Old Street"
    await asyncio.wait_for(rig.send(_fix(0, OUT), settle=False), 5)
    await asyncio.sleep(0)
    rig.locate_result = "New Street"
    await asyncio.wait_for(
        rig.send(_fix(100, _north(OUT, 90), 1.0, "walking"), settle=False), 5
    )
    assert await rig.live() == (None, None)
    rig.gate.set()
    await rig.settle()
    assert await rig.live() == ("New Street", None)
    assert len(rig.lookups) == 2


async def test_driving_uses_trace_match_not_lookup(rig):
    assert await _drive(rig) == ("A96", None)
    rig.match_result = "B9010"
    assert (await rig.send(_fix(30, _north(OUT, 300), 10.0, "automotive")))[0] == "B9010"
    assert rig.lookups == []


async def test_throttled_match_keeps_road(rig):
    await _drive(rig)
    live = await rig.send(_fix(22, _north(OUT, 260), 30.0, "automotive"))
    assert live == ("A96", None)
    assert rig.lookups == []


async def test_failed_match_far_away_drops_old_road_then_falls_back(rig):
    await _drive(rig)
    rig.match_result = RuntimeError("no match")
    rig.locate_result = RuntimeError("down")
    far = _north(OUT, 1200)
    assert await rig.send(_fix(80, far, 20.0, "automotive")) == (None, None)
    # Backed off: the next fix does not hammer an unavailable matcher.
    await rig.send(_fix(90, _north(OUT, 1400), 20.0, "automotive"))
    assert len(rig.lookups) == 1
    rig.locate_result = "High Street"
    rig.rt.device_states[rig.device_id].road_retry_at = 0.0
    live = await rig.send(_fix(100, _north(OUT, 1600), 20.0, "automotive"))
    assert live == ("High Street", None)


async def test_dwelling_keeps_matched_road(rig):
    await _drive(rig)
    stop = _north(OUT, 200)
    for i in range(4):
        live = await rig.send(_fix(30 + i * 20, stop))
    assert rig.rt.device_states[rig.device_id].state == "DWELL_PENDING"
    assert live == ("A96", None)
    assert rig.lookups == []


async def test_unnamed_match_is_looked_up_only_after_stopping(rig):
    rig.match_result = None
    assert await _drive(rig) == (None, None)
    assert rig.lookups == []
    for i in range(4):
        live = await rig.send(_fix(30 + i * 20, _north(OUT, 200)))
    assert live == ("High Street", None)
    assert len(rig.lookups) == 1


async def test_whole_trip_in_one_batch_resolves_final_position(rig):
    end = _north(OUT, 600)
    live = await rig.send(
        _fix(0, OUT),
        _fix(10, _north(OUT, 100), 10.0, "automotive"),
        _fix(60, end, 10.0, "automotive"),
        *[_fix(70 + i * 60, end) for i in range(6)],
    )
    assert rig.rt.device_states[rig.device_id].state == "FINALISING"
    assert live == ("High Street", None)
    assert [round(p[0], 6) for p in rig.lookups] == [round(end[0], 6)]


async def test_restart_with_old_name_refreshes_on_parked_heartbeat(rig):
    # Parked row written before this feature: the name belongs to a distant snap.
    await rig.edit(last_lat=OUT[0], last_lon=OUT[1], last_seen_ts=START,
                   last_snapped_lat=HOME[0], last_snapped_lon=HOME[1], last_road_name="Stale Road")
    # A starburst-suppressed heartbeat is enough; the phone does not have to move.
    assert await rig.send(_fix(60, OUT)) == ("High Street", None)
    assert len(rig.lookups) == 1


async def test_replayed_old_batch_does_not_change_road(rig):
    await rig.send(_fix(5000, OUT))
    rig.rt.device_states.clear()  # restart: the state machine forgets its cursor
    await rig.edit(last_snapped_lat=OUT[0], last_snapped_lon=OUT[1])
    assert await _drive(rig, 0, (57.70, -3.4)) == ("High Street", None)


async def test_rejected_fix_does_not_move_road(rig):
    await rig.send(_fix(0, OUT))
    live = await rig.send(_fix(60, _north(OUT, 900), accuracy=400.0))
    assert live == ("High Street", None)
    assert len(rig.lookups) == 1


# ------------------------------------------------------- live position follows the phone
def _shown(device):
    """Position the UI and HA tracker show: snapped when present, else the raw fix."""
    if device["last_snapped_lat"] is not None:
        return device["last_snapped_lat"], device["last_snapped_lon"]
    return device["last_lat"], device["last_lon"]


async def _shown_live(rig):
    return _shown((await rig.rt.build_snapshot())["devices"][0])


@pytest.fixture()
def published(rig, monkeypatch):
    sent = []

    async def publish(device, last_trip=None):
        sent.append(device)

    monkeypatch.setattr(rig.rt.ha, "publish_device", publish)
    return sent


async def test_moving_shows_snap_only_while_it_is_near_the_fix(rig, published):
    async def offset_match(points, options):
        return {"last_snapped_lat": points[-1]["lat"], "last_snapped_lon": OUT[1] + 0.0002,
                "last_road_name": "A96", "trail": []}

    rig.rt.matching.live_match = offset_match
    await _drive(rig)
    assert await _shown_live(rig) == (_north(OUT, 200)[0], OUT[1] + 0.0002)
    # One fix every six minutes leaves nothing to match, so the old snap must not stick.
    for i in range(1, 4):
        spot = _north(OUT, 200 + i * 2000)
        await rig.send(_fix(20 + i * 360, spot, 15.0, "automotive"))
        assert rig.rt.device_states[rig.device_id].state == "MOVING"
        assert await _shown_live(rig) == spot
        assert _shown(published[-1]) == spot


async def test_failed_matches_do_not_freeze_position(rig, published):
    await _drive(rig)
    rig.match_result = RuntimeError("no match")
    spot = _north(OUT, 500)
    await rig.send(_fix(50, spot, 10.0, "automotive"))
    assert await _shown_live(rig) == spot
    assert _shown(published[-1]) == spot


async def test_dwelling_shows_the_fix_not_the_last_snap(rig):
    await _drive(rig)
    for i in range(4):
        spot = _north(OUT, 220 + i)
        await rig.send(_fix(30 + i * 20, spot))
    assert rig.rt.device_states[rig.device_id].state == "DWELL_PENDING"
    assert await _shown_live(rig) == spot


async def test_existing_parked_device_shows_raw_position_after_restart(rig):
    await rig.edit(last_lat=OUT[0], last_lon=OUT[1], last_seen_ts=START,
                   last_snapped_lat=HOME[0], last_snapped_lon=HOME[1])
    assert await _shown_live(rig) == OUT


async def test_leaving_zone_on_foot_reaches_home_assistant(rig, published):
    await rig.send(_fix(0, HOME))
    assert published[-1]["last_place_name"] == "Home"
    outside = _north(HOME, 130)
    await rig.send(_fix(120, outside, 1.2, "walking"))
    assert _shown(published[-1]) == outside
    assert published[-1]["last_place_name"] is None
    # The road arrives from the background lookup, after the position.
    assert published[-1]["last_road_name"] == "High Street"


async def test_slow_ha_event_cannot_overwrite_newer_road(rig, published, monkeypatch):
    async def slow_event(name, data):
        await rig.settle()  # the road lookup finishes before this request publishes

    monkeypatch.setattr(rig.rt.ha, "fire_event", slow_event)
    await rig.send(_fix(0, HOME))
    await rig.send(_fix(120, _north(HOME, 130), 1.2, "walking"))
    assert published[-1]["last_road_name"] == "High Street"


async def test_parked_heartbeat_refreshes_last_seen_but_not_position(rig, published):
    await rig.send(_fix(0, OUT))
    await rig.send({**_fix(600, _north(OUT, 10)), "battery_pct": 41.0, "is_charging": True})
    device = (await rig.rt.build_snapshot())["devices"][0]
    assert (device["last_seen_ts"], device["battery_pct"]) == (START + 600, 41.0)
    assert device["is_charging"] is True
    assert _shown(device) == OUT
    assert published[-1]["last_seen_ts"] == START + 600
    # A fix delayed past that heartbeat is archived, and an inaccurate one proves nothing.
    await rig.send(_fix(300, _north(OUT, 400)))
    await rig.send(_fix(900, OUT, accuracy=400.0))
    device = (await rig.rt.build_snapshot())["devices"][0]
    assert device["last_seen_ts"] == START + 600
    assert _shown(device) == OUT


# --------------------------------------------------------------- Valhalla /locate client
def _locate_options(reply, status=200, seen=None):
    def handler(request):
        if seen is not None:
            seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json=reply)

    return {"valhalla_url": "http://valhalla", "http_transport": httpx.MockTransport(handler)}


def _edge(distance, *names):
    return {"distance": distance, "edge_info": {"names": list(names)}}


async def test_locate_picks_closest_named_road_and_bounds_request():
    seen = []
    reply = [{"edges": [_edge(41.0, "Far Road"), _edge(3.0), _edge(12.5, "Near Street", "B1"),
                        _edge(900.0, "Distant Road")]}]
    assert await matching.locate_road(*OUT, _locate_options(reply, seen=seen)) == "Near Street"
    path, payload = seen[0]
    assert path == "/locate"
    assert payload["costing"] == "auto" and payload["verbose"] is True
    assert payload["locations"] == [
        {"lat": OUT[0], "lon": OUT[1], "radius": 60, "search_cutoff": 60}
    ]


@pytest.mark.parametrize("reply,status", [
    ([{"edges": []}], 200),
    ([{"edges": None}], 200),
    ([{"edges": [_edge(61.0, "Distant Road")]}], 200),
    ([{"edges": [_edge(5.0)]}], 200),
    ([{"edges": [{"edge_info": {"names": ["No Distance"]}}]}], 200),
    ({"error_code": 171, "error": "No suitable edges near location"}, 400),
])
async def test_locate_returns_none_without_a_nearby_named_road(reply, status):
    assert await matching.locate_road(*OUT, _locate_options(reply, status)) is None


async def test_locate_failure_raises_without_position():
    for reply, status in [({"error_code": 106}, 404), ({}, 200), ([], 200)]:
        with pytest.raises(matching.MatchingError) as error:
            await matching.locate_road(*OUT, _locate_options(reply, status))
        assert str(OUT[0]) not in str(error.value)


# ------------------------------------------------------------------ live match road name
@pytest.mark.parametrize("gap_m,expected", [(30, "A96"), (600, None)])
async def test_live_match_only_inherits_a_nearby_road_name(gap_m, expected):
    from backend.geo import encode_polyline6

    positions = [OUT, _north(OUT, 20), _north(OUT, 20 + gap_m)]
    reply = {
        "units": "kilometers",
        "shape": encode_polyline6([list(p) for p in positions[:2]]),
        "edges": [{"names": ["A96"], "length": 0.02, "id": 1, "way_id": 1,
                   "begin_shape_index": 0, "end_shape_index": 1}],
        "matched_points": [
            {"lat": p[0], "lon": p[1], "type": "matched", "edge_index": 0,
             "distance_along_edge": 0.5} for p in positions[:2]
        ] + [{"lat": positions[2][0], "lon": positions[2][1], "type": "unmatched"}],
    }
    points = [_fix(i * 5, p, 10.0, "automotive") for i, p in enumerate(positions)]
    updates = await matching.live_match(points, _locate_options(reply))
    assert updates["last_road_name"] == expected
