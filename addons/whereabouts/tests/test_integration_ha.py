"""Home Assistant zone import, persistence and live update checks."""
from __future__ import annotations

import importlib
import inspect
import logging
from unittest.mock import AsyncMock

import pytest

from backend.integration import HaClient


def test_ha_module_exports_match_contract():
    try:
        module = importlib.import_module("backend.ha")
    except ImportError:  # pragma: no cover - module owned by another agent
        pytest.skip("backend.ha not present yet")
    for name in ("fetch_zones", "publish_device", "fire_event"):
        assert hasattr(module, name)
        assert inspect.iscoroutinefunction(getattr(module, name))


async def test_ha_fetch_zones_shape(monkeypatch, tmp_settings):
    import httpx

    from backend.db import run_migrations
    from backend.runtime import Runtime

    class StubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.method == "GET"
            assert request.url.path == "/core/api/states"
            assert request.headers.get("authorization") == "Bearer test-supervisor-token"
            return httpx.Response(
                200,
                json=[
                    {
                        "entity_id": "zone.home",
                        "state": "0",
                        "attributes": {
                            "friendly_name": "Home",
                            "latitude": 57.648,
                            "longitude": -3.322,
                            "radius": 100,
                        },
                    }
                ],
            )

    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = StubTransport()
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    monkeypatch.delenv("WHEREABOUTS_HA_URL", raising=False)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test-supervisor-token")

    # Start with the same empty database and real HA adapter used by the app.
    monkeypatch.delenv("WHEREABOUTS_HA_MODULE", raising=False)
    run_migrations(tmp_settings.db_path)
    rt = Runtime(tmp_settings)
    try:
        await rt.start_zone_sync()
        snapshot = await rt.build_snapshot()
        assert len(rt.zones) == len(snapshot["places"]) == 1
        zone = snapshot["places"][0]
    finally:
        await rt.close()
    assert {"ha_entity_id", "name", "lat", "lon", "radius_m"} <= set(zone)
    assert zone["ha_entity_id"] == "zone.home"
    assert zone["name"] == "Home"


async def test_missing_supervisor_token_is_visible_at_normal_log_level(monkeypatch, caplog):
    monkeypatch.delenv("WHEREABOUTS_HA_MODULE", raising=False)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    with caplog.at_level(logging.WARNING, logger="whereabouts.ha"):
        assert await HaClient().fetch_zones() is None
    assert "SUPERVISOR_TOKEN is not set" in caplog.text


async def test_zone_refresh_pushes_committed_changes_to_open_socket(client, monkeypatch):
    """An open socket stops polling, so recovery must reach it even with no GPS updates."""
    rt = client["rt"]
    socket = AsyncMock()
    await rt.broadcaster.connect(socket, await rt.build_snapshot())
    socket.send_json.reset_mock()
    updated = [dict(rt.zones[0], name="Updated")]
    fetch = AsyncMock(side_effect=[None, updated, updated, []])
    monkeypatch.setattr(rt.ha, "fetch_zones", fetch)

    await rt.sync_zones()  # outage
    socket.send_json.assert_not_awaited()
    await rt.sync_zones()  # recovery, rename and removal
    snapshot = (await client["ui"].get("/api/live")).json()
    assert [p["name"] for p in snapshot["places"]] == ["Updated"]
    socket.send_json.assert_awaited_once_with(snapshot)

    socket.send_json.reset_mock()
    await rt.sync_zones()  # identical refresh
    socket.send_json.assert_not_awaited()
    await rt.sync_zones()  # final zone removed
    socket.send_json.assert_awaited_once_with(await rt.build_snapshot())
    assert socket.send_json.await_args.args[0]["places"] == []


async def test_failed_zone_write_is_retried_before_broadcast(runtime, monkeypatch, caplog):
    from backend import store

    before = runtime.zones
    updated = [dict(before[0], name="Updated")]
    monkeypatch.setattr(runtime.ha, "fetch_zones", AsyncMock(return_value=updated))
    monkeypatch.setattr(runtime, "broadcast", AsyncMock())
    with monkeypatch.context() as patch:
        patch.setattr(store, "sync_places", AsyncMock(side_effect=RuntimeError("private data")))
        assert await runtime.sync_zones() == before
    assert "private data" not in caplog.text
    runtime.broadcast.assert_not_awaited()
    assert await runtime.sync_zones() == updated
    runtime.broadcast.assert_awaited_once()


async def test_zone_outage_keeps_stored_places(runtime, monkeypatch):
    """HA being unreachable must not delete synced places (data loss)."""
    from backend.store import list_places

    async with runtime.session_factory() as session:
        before = {p.name for p in await list_places(session)}
    assert before == {"Home", "Work"}

    async def unreachable():
        return None

    monkeypatch.setattr(runtime.ha, "fetch_zones", unreachable)
    zones = await runtime.sync_zones()
    assert {z["name"] for z in zones} == before
    async with runtime.session_factory() as session:
        assert {p.name for p in await list_places(session)} == before
