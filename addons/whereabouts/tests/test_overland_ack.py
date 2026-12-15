"""POST /ingest/overland must acknowledge every batch it has dealt with.

Overland (iOS) posts its OLDEST queued points and deletes them only when the 2xx reply is a JSON
object whose "result" is exactly "ok"; otherwise it re-sends the same points forever. It also acts
on "set", "geocode" and "error" keys, so these tests compare whole replies.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import ingest_api
from backend.models import RawPoint
from backend.pipeline import ingest_points

START_TS = 1797280000  # in the past: the pre-filter rejects fixes from the future
STEP_S = 4
NOTHING_STORED = {"stored": 0, "valid": 0, "rejected": 0, "trips_started": 0, "trips_finished": 0}
OWNTRACKS_FIX = {"_type": "location", "tst": START_TS, "lat": 57.648, "lon": -3.322, "acc": 8}


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fix(i: int, **properties) -> dict:
    """The i-th point of a drive north at about 8 m/s, as Overland queues it."""
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-3.322, round(57.648 + i * 0.0003, 6)]},
        "properties": {
            "timestamp": _iso(START_TS + i * STEP_S),
            "horizontal_accuracy": 8.0,
            "speed": 8.0,
            "motion": ["driving"],
            "battery_level": 0.8,
            "battery_state": "unplugged",
            **properties,
        },
    }


def _drive(count: int) -> list[dict]:
    return [_fix(i) for i in range(count)]


async def _create_device(client) -> dict:
    resp = await client["ui"].post("/api/devices", json={"name": "Mauro"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _post(client, path: str, token: str, **body) -> httpx.Response:
    return await client["ingest"].post(path, headers=_auth(token), **body)


async def _stored_points(client) -> int:
    async with client["rt"].session_factory() as session:
        return (await session.execute(select(func.count()).select_from(RawPoint))).scalar_one()


class FakeOverland:
    """Overland's queue: post the oldest N points, delete them only when the reply says "ok"."""

    def __init__(self, client, token: str, points: list[dict], batch_size: int = 200) -> None:
        self.client = client
        self.token = token
        self.queue = list(points)
        self.batch_size = batch_size

    async def flush(self, max_posts: int) -> None:
        for _ in range(max_posts):
            batch = self.queue[: self.batch_size]
            if not batch:
                return
            resp = await _post(
                self.client, "/ingest/overland", self.token, json={"locations": batch}
            )
            if resp.is_success and resp.json().get("result") == "ok":
                del self.queue[: len(batch)]


async def test_queue_empties_when_its_first_batch_is_already_stored(client):
    """The live failure: the stored batch was never acknowledged, so both phones froze."""
    token = (await _create_device(client))["token"]
    points = _drive(450)
    first = await _post(client, "/ingest/overland", token, json={"locations": points[:200]})
    assert first.json()["stored"] == 200

    phone = FakeOverland(client, token, points)
    await phone.flush(max_posts=10)

    assert len(phone.queue) == 0
    live = (await client["ui"].get("/api/live")).json()
    assert live["devices"][0]["last_seen_ts"] == START_TS + 449 * STEP_S


async def test_new_points_are_acknowledged(client):
    token = (await _create_device(client))["token"]
    resp = await _post(client, "/ingest/overland", token, json={"locations": _drive(2)})
    assert resp.status_code == 200
    counts = {**NOTHING_STORED, "stored": 2, "valid": 2, "trips_started": 1}
    assert resp.json() == {"result": "ok", **counts}
    assert await _stored_points(client) == 2


async def test_nothing_is_acknowledged_before_the_commit(client, monkeypatch):
    token = (await _create_device(client))["token"]

    async def failing_commit(self):
        raise OSError("disk full")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    # Return what the phone would receive instead of re-raising the app's error here.
    transport = httpx.ASGITransport(
        app=ingest_api.create_ingest_app(client["rt"]), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://ingest") as ingest:
        resp = await ingest.post(
            "/ingest/overland", json={"locations": _drive(2)}, headers=_auth(token)
        )
    assert resp.status_code == 500
    assert await _stored_points(client) == 0


async def test_replayed_batch_is_acknowledged(client):
    token = (await _create_device(client))["token"]
    batch = {"locations": _drive(2)}
    assert (await _post(client, "/ingest/overland", token, json=batch)).json()["stored"] == 2
    replay = await _post(client, "/ingest/overland", token, json=batch)
    assert replay.status_code == 200
    assert replay.json() == {"result": "ok", **NOTHING_STORED}


@pytest.mark.parametrize(
    "payload",
    [
        {"locations": []},
        {"locations": [_fix(0, timestamp=None), _fix(1, timestamp="not a date")]},
        {"unexpected": True},
    ],
)
async def test_batch_without_usable_points_is_acknowledged_and_logged(client, caplog, payload):
    dev = await _create_device(client)
    resp = await _post(client, "/ingest/overland", dev["token"], json=payload)
    assert resp.status_code == 200
    assert resp.json() == {"result": "ok", "stored": 0, "valid": 0, "rejected": 0}

    [record] = [r for r in caplog.records if r.name.startswith("whereabouts")]
    assert record.levelno == logging.WARNING
    # The device id is the only request data in the message: no coordinates, payload or token.
    assert record.args == (dev["id"],)


@pytest.mark.parametrize("revoke", ["rotate", "delete"])
@pytest.mark.parametrize(
    ("path", "payload"),
    [("/ingest/overland", {"locations": _drive(2)}), ("/ingest/owntracks", OWNTRACKS_FIX)],
)
async def test_token_revoked_mid_request_is_a_401(client, monkeypatch, path, payload, revoke):
    dev = await _create_device(client)

    async def revoke_then_ingest(rt, device, points):
        # The request is authenticated by now, but not yet re-checked under the ingest lock.
        url = f"/api/devices/{dev['id']}"
        if revoke == "rotate":
            resp = await client["ui"].post(f"{url}/rotate-token")
        else:
            resp = await client["ui"].delete(url)
        assert resp.is_success, resp.text
        return await ingest_points(rt, device, points)

    monkeypatch.setattr(ingest_api, "ingest_points", revoke_then_ingest)
    resp = await _post(client, path, dev["token"], json=payload)
    assert resp.status_code == 401
    assert resp.json() == {"detail": "invalid token"}
    assert await _stored_points(client) == 0


@pytest.mark.parametrize("path", ["/ingest/overland", "/ingest/owntracks"])
async def test_error_replies_are_unchanged(client, path):
    token = (await _create_device(client))["token"]
    missing = await client["ingest"].post(path, json={"locations": _drive(2)})
    assert (missing.status_code, missing.json()) == (401, {"detail": "missing bearer token"})
    wrong = await _post(client, path, "wrong-token", json={"locations": _drive(2)})
    assert (wrong.status_code, wrong.json()) == (401, {"detail": "invalid token"})
    for body in (b"", b"{not json", b"null"):
        bad = await _post(client, path, token, content=body)
        assert (bad.status_code, bad.json()) == (400, {"detail": "invalid JSON body"}), body


async def test_owntracks_success_replies_are_unchanged(client):
    token = (await _create_device(client))["token"]
    for payload, expected in (
        (OWNTRACKS_FIX, {**NOTHING_STORED, "stored": 1, "valid": 1}),
        (OWNTRACKS_FIX, NOTHING_STORED),  # replay
        ({"_type": "status"}, {"stored": 0, "valid": 0, "rejected": 0}),  # no usable point
    ):
        resp = await _post(client, "/ingest/owntracks", token, json=payload)
        assert (resp.status_code, resp.json()) == (200, expected)
