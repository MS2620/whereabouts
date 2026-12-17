"""OwnTracks on Android and iOS, from signing in to a finished trip. Synthetic positions only.

The Android messages follow what OwnTracks 2.6.0 really sends: one message per request, zeros
left out, and while standing still in "Significant changes" mode only a ping every 15 minutes
that repeats the last fix with its old time.
"""
from __future__ import annotations

import base64
import logging

import pytest
from sqlalchemy import func, select

from backend.models import RawPoint
from backend.parsers import PING_STILL_S, parse_owntracks
from backend.security import extract_token
from backend.worker import process_trip

T0 = 1797280000
M = 1 / 111195.0
LAT, LON = 57.70, -3.322  # far from the zones in tests.fakes.fakeha
URL = "/ingest/owntracks"
SIGNIFICANT, MOVE = 1, 2


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def android(t: int, north: float, kmh: int = 0, *, mode: int = MOVE, **extra) -> dict:
    """A location message from Android ``t`` seconds after T0, ``north`` metres from the start."""
    message = {
        "_type": "location", "_id": f"{t & 0xFFFFFFFF:08x}", "topic": "owntracks/phone/pixel", "tid": "xl",
        "created_at": T0 + t, "tst": T0 + t, "lat": round(LAT + north * M, 7), "lon": LON,
        "acc": 5, "alt": 20, "vel": kmh, "batt": 64, "bs": 1, "m": mode, "source": "fused",
        "conn": "m", "inregions": [],
    }
    return {k: v for k, v in {**message, **extra}.items() if v != 0}


def ping(t: int, last_fix: dict) -> dict:
    """What Android sends every 15 minutes while it has no new fix."""
    return {**last_fix, "t": "p", "created_at": T0 + t, "_id": "0badcafe"}


class Phone:
    """Sends one message per request, as OwnTracks does, and expects a list back."""

    def __init__(self, client, device: dict) -> None:
        self.client, self.device_id = client, device["id"]
        self.headers = {"Authorization": basic("phone", device["token"])}

    async def send(self, *messages: dict) -> None:
        for message in messages:
            resp = await self.client["ingest"].post(URL, json=message, headers=self.headers)
            assert (resp.status_code, resp.json()) == (200, []), resp.text

    async def live(self) -> dict:
        return (await self.client["ui"].get("/api/live")).json()["devices"][0]

    async def trips(self) -> list[dict]:
        rt = self.client["rt"]
        while not rt.trip_queue.empty():
            job = rt.trip_queue.get_nowait()
            await process_trip(rt, job["trip_id"], rematch=job["rematch"])
        return (await self.client["ui"].get(f"/api/trips?device_id={self.device_id}")).json()


@pytest.fixture()
async def phone(client) -> Phone:
    resp = await client["ui"].post("/api/devices", json={"name": "Android"})
    return Phone(client, resp.json())


async def stored(client) -> int:
    async with client["rt"].session_factory() as session:
        return (await session.execute(select(func.count()).select_from(RawPoint))).scalar_one()


# ------------------------------------------------------------------ signing in
@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer abc-_1", "abc-_1"),
        ("bearer   abc ", "abc"),
        (basic("phone", "abc-_1"), "abc-_1"),
        (basic("", "abc"), "abc"),
        (basic("a:b", "abc"), "abc"),
        (basic("Zoë", "abc"), "abc"),
        (basic("phone", "abc").replace("Basic", "basic"), "abc"),
        (basic("phone", ""), None),
        ("Basic", None),
        ("Basic not-base64!", None),
        ("Basic " + base64.b64encode(b"phone:\xff\xfe").decode(), None),
        ("Digest abc", None),
        ("abc", None),
        ("", None),
        (None, None),
    ],
)
def test_token_from_header(header, token):
    assert extract_token(header) == token


async def test_username_is_ignored_and_a_wrong_password_is_refused(client, phone):
    token = base64.b64decode(phone.headers["Authorization"].split()[1]).decode().partition(":")[2]
    for path, body in ((URL, android(0, 0)), ("/ingest/overland", {"locations": []})):
        for user in ("phone", "", "someone else"):
            good = await client["ingest"].post(path, json=body, headers={"Authorization": basic(user, token)})
            assert good.status_code == 200, (path, user)
        for password, detail in ((token[:-1], "invalid token"), ("", "missing bearer token")):
            bad = await client["ingest"].post(path, json=body, headers={"Authorization": basic(token, password)})
            assert (bad.status_code, bad.json()) == (401, {"detail": detail}), path


# ------------------------------------------------------------------ messages
async def test_messages_without_a_position_are_accepted_and_ignored(client, phone, caplog):
    """A refused message blocks the phone's queue: it is sent again before any newer one."""
    await phone.send(
        {"_type": "status", "_id": "1", "android": {"wifi": 1, "ps": 0}},
        {"_type": "transition", "wtst": T0, "tst": T0, "lat": LAT, "lon": LON, "acc": 5, "event": "enter"},
        {"_type": "waypoint", "desc": "Gran's house", "tst": T0, "lat": LAT, "lon": LON, "rad": 100},
        {"_type": "waypoints", "waypoints": []},
    )
    cleared = await client["ingest"].post(URL, content=b"", headers=phone.headers)
    assert (cleared.status_code, cleared.json()) == (200, [])
    assert await stored(client) == 0
    assert not [r for r in caplog.records if r.name.startswith("whereabouts")]


async def test_message_sent_twice_is_stored_once(client, phone):
    """The phone sends it again when the answer got lost."""
    await phone.send(android(0, 0), android(0, 0))
    assert await stored(client) == 1


async def test_encrypted_messages_are_reported_in_the_log(client, phone, caplog):
    await phone.send({"_type": "encrypted", "data": "c2VjcmV0"})
    [record] = [r for r in caplog.records if r.name.startswith("whereabouts")]
    assert record.levelno == logging.WARNING and "encryption key" in record.getMessage()
    assert record.args == (phone.device_id,)  # nothing else about the request


def test_values_are_read_as_owntracks_defines_them():
    [p] = parse_owntracks(android(0, 0, 36))
    assert p["speed_mps"] == pytest.approx(10.0) and p["battery_pct"] == 64.0
    charging = [parse_owntracks(android(0, 0, bs=bs))[0]["is_charging"] for bs in (0, 1, 2, 3)]
    assert charging == [None, False, True, True]
    assert parse_owntracks(android(0, 0, batt=1))[0]["battery_pct"] == 1.0  # not 100


def test_missing_speed_means_standing_still_only_where_that_is_certain():
    def speed(message):
        return parse_owntracks(message)[0]["speed_mps"]

    assert speed(android(0, 0, 0)) == 0.0  # Android by GPS leaves the zero out
    assert speed(android(0, 0, 0, mode=SIGNIFICANT)) is None  # a Wi-Fi fix has no speed
    iphone = {"_type": "location", "tst": T0, "lat": LAT, "lon": LON, "m": MOVE}
    assert speed(iphone) is None and speed({**iphone, "vel": 0}) == 0.0


def test_ping_tells_that_the_phone_is_still_there():
    fix = android(0, 0, 50, mode=SIGNIFICANT)
    points = parse_owntracks(ping(900, fix))
    assert [p["ts_utc"] - T0 for p in points] == [1, 47, 900]
    assert {(p["lat"], p["lon"], p["speed_mps"]) for p in points} == {(fix["lat"], fix["lon"], 0.0)}
    # Shortly after a fix it may be between two of them, so the ping says nothing new.
    [same] = parse_owntracks(ping(PING_STILL_S - 1, fix))
    assert same["ts_utc"] == T0 and same["speed_mps"] == pytest.approx(50 / 3.6)
    # iOS already gives a ping the current time.
    [now] = parse_owntracks({"_type": "location", "t": "p", "tst": T0 + 900, "lat": LAT, "lon": LON})
    assert now["ts_utc"] == T0 + 900


# ------------------------------------------------------------------ whole journeys
def drive(t: int, frm: float, seconds: int, *, every: int, kmh: int = 50, mode: int = MOVE) -> list[dict]:
    return [android(t + i, frm + kmh / 3.6 * i, kmh, mode=mode) for i in range(0, seconds + 1, every)]


def still(t: int, at: float, seconds: int, *, every: int = 10) -> list[dict]:
    return [android(t + i, at) for i in range(0, seconds + 1, every)]


@pytest.mark.parametrize("every", [1, 2, 5, 10, 30])
async def test_drive_in_move_mode(phone, every):
    """However often it reports: no label ever says that it is in a car."""
    await phone.send(*still(0, 0, 60))
    await phone.send(*drive(60, 0, 300, every=every))
    live = await phone.live()
    assert live["state"] == "MOVING" and live["last_speed_mph"] == pytest.approx(31.1, abs=0.1)

    end = 300 * 50 / 3.6
    await phone.send(*still(370, end, 30))  # a red light
    live = await phone.live()
    assert live["state"] == "MOVING" and live["last_speed_mph"] == 0.0
    await phone.send(*drive(410, end, 120, every=every), *still(540, end + 120 * 50 / 3.6, 200))

    live = await phone.live()
    assert (live["last_speed_mph"], live["battery_pct"], live["is_charging"]) == (0.0, 64.0, False)
    [trip] = await phone.trips()
    assert (trip["status"], trip["travel_mode"]) == ("completed", "auto")
    assert 60 <= trip["started_at"] - T0 <= 60 + 2 * max(every, 6)
    assert trip["ended_at"] - T0 == 530
    assert (await phone.live())["state"] == "PARKED"


async def test_walking_about_is_not_a_drive(phone):
    """Android does not say when it is on foot, so anything up to a run must not start a trip."""
    await phone.send(*drive(0, 0, 600, every=2, kmh=5), *drive(602, 840, 300, every=2, kmh=15))
    assert (await phone.live())["state"] == "PARKED" and await phone.trips() == []


async def test_drive_in_significant_mode_ends_with_the_first_ping(phone):
    trip = drive(0, 0, 600, every=60, mode=SIGNIFICANT)
    await phone.send(*trip)
    assert (await phone.live())["state"] == "MOVING"

    await phone.send(ping(600 + 840, {**trip[-1], "batt": 61}))
    [done] = await phone.trips()
    assert done["status"] == "completed" and done["ended_at"] - T0 == 600
    live = await phone.live()
    assert (live["state"], live["last_speed_mph"], live["battery_pct"]) == ("PARKED", 0.0, 61.0)
    assert live["last_seen_ts"] == T0 + 1440

    # Parked overnight: every ping shows that the phone is alive, and nothing else changes.
    for n in range(2, 6):
        await phone.send(ping(600 + 840 * n, {**trip[-1], "batt": 61 - n}))
        live = await phone.live()
        assert (live["last_seen_ts"], live["battery_pct"]) == (T0 + 600 + 840 * n, 61.0 - n)
    assert len(await phone.trips()) == 1
    # And the next drive is a new trip from where it stood.
    await phone.send(*drive(5000, 600 * 50 / 3.6, 300, every=60, mode=SIGNIFICANT))
    assert (await phone.live())["state"] == "MOVING" and len(await phone.trips()) == 2
