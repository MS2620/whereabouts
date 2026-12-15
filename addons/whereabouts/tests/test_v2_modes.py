"""Matching availability, map settings and raw-GPS finalisation (v2.0 modes)."""
from __future__ import annotations

from backend import regions_catalog as rc
from backend.models import Device, RawPoint, Trip
from backend.pipeline import ingest_points
from backend.roads import request_road
from backend.security import hash_token
from backend.worker import process_trip

START = 1797287000


def _point(ts: int, lat: float, lon: float, speed: float = 12.0) -> dict:
    return {
        "ts_utc": ts,
        "lat": lat,
        "lon": lon,
        "accuracy_m": 6.0,
        "speed_mps": speed,
        "bearing_deg": 0.0,
        "altitude_m": 0.0,
        "activity": "automotive",
        "battery_pct": 80.0,
        "is_charging": False,
    }


async def _device(rt, name: str = "Modes") -> Device:
    async with rt.session_factory() as session:
        device = Device(name=name, token_hash=hash_token("t"), state="PARKED")
        session.add(device)
        await session.commit()
        await session.refresh(device)
        return device


# --------------------------------------------------------------------- modes


def test_effective_map_mode_follows_pmtiles_and_user_setting(runtime):
    assert runtime.effective_map_mode() == "offline"
    runtime.user_settings.map_mode = "online"
    assert runtime.effective_map_mode() == "online"
    runtime.user_settings.map_mode = "offline"
    assert runtime.effective_map_mode() == "offline"


def test_effective_valhalla_mode_uses_local_matching_module(runtime):
    # conftest points WHEREABOUTS_MATCHING_MODULE at the deterministic fake.
    assert runtime.effective_valhalla_mode() == "local"
    runtime.user_settings.valhalla_mode = "off"
    assert runtime.effective_valhalla_mode() == "off"
    runtime.user_settings.valhalla_mode = None
    runtime.options.valhalla_mode = "remote"
    assert runtime.effective_valhalla_mode() == "remote"


def test_options_for_remote_uses_key_but_public_config_redacts(runtime):
    runtime.user_settings.valhalla_mode = "remote"
    runtime.user_settings.remote_valhalla_url = "https://valhalla.example"
    runtime.user_settings.remote_valhalla_api_key = "secret-key-123"
    runtime.user_settings.remote_api_key_mode = "bearer"

    options = runtime.options_for(7)
    assert options["valhalla_url"] == "https://valhalla.example"
    assert options["valhalla_api_key"] == "secret-key-123"
    assert options["valhalla_api_key_mode"] == "bearer"
    assert options["device_id"] == 7


async def test_remote_live_matching_needs_opt_in(runtime):
    runtime.user_settings.valhalla_mode = "remote"
    runtime.user_settings.remote_valhalla_url = "https://valhalla.example"
    assert runtime.should_run_live_matching() is False
    assert runtime.should_run_trip_matching() is True
    runtime.user_settings.remote_live_matching = True
    assert runtime.should_run_live_matching() is True


async def test_explicit_off_disables_even_an_injected_transport(runtime):
    runtime.options.valhalla_mode = "off"
    assert runtime.should_run_live_matching({"http_transport": object()}) is False
    assert runtime.should_run_trip_matching({"http_transport": object()}) is False


async def test_public_config_never_exposes_the_remote_key(runtime):
    runtime.user_settings.remote_valhalla_api_key = "top-secret"
    full = await runtime.map_config_full()
    assert "remote_valhalla_api_key" not in full["settings"]
    assert full["settings"]["has_remote_api_key"] is True
    assert "top-secret" not in repr(full)


async def test_map_config_summary_and_snapshot(runtime):
    runtime.user_settings.selected_region_id = "europe/great-britain"
    summary = await runtime.map_config_summary()
    expected_center = rc.bbox_center_and_zoom(
        rc.get_region("europe/great-britain")["bbox"]
    )
    assert summary["default_center"] == expected_center
    assert summary["map_mode"] == "offline"
    assert summary["pmtiles_available"] is True
    assert summary["pending_rematch_count"] == 0
    assert summary["active_job"] is None

    snapshot = await runtime.build_snapshot()
    assert set(snapshot) == {"devices", "places", "units", "map_config"}
    assert snapshot["map_config"]["valhalla_mode"] == "local"


async def test_pending_rematch_count_counts_unmatched_and_failed(runtime):
    device = await _device(runtime)
    async with runtime.session_factory() as session:
        session.add_all(
            [
                Trip(device_id=device.id, status="unmatched", started_at=START),
                Trip(device_id=device.id, status="match_failed", started_at=START + 10),
                Trip(device_id=device.id, status="completed", started_at=START + 20),
            ]
        )
        await session.commit()
    assert await runtime.pending_rematch_count() == 2


# ------------------------------------------------------------ raw finalisation


async def test_worker_finalises_raw_gps_when_matching_is_off(runtime, monkeypatch):
    runtime.options.valhalla_mode = "off"
    device = await _device(runtime, "Raw")
    async with runtime.session_factory() as session:
        trip = Trip(
            device_id=device.id,
            status="finalising",
            started_at=START,
            ended_at=START + 60,
        )
        session.add(trip)
        await session.commit()
        await session.refresh(trip)
        for index in range(6):
            session.add(
                RawPoint(
                    device_id=device.id,
                    ts_utc=START + index * 10,
                    lat=57.7 + index * 0.0003,
                    lon=-3.32,
                    speed_mps=10.0,
                    is_valid=True,
                    trip_id=trip.id,
                )
            )
        await session.commit()
        trip_id = trip.id

    async def boom(*_args, **_kwargs):
        raise AssertionError("map matching must not run when Valhalla is off")

    monkeypatch.setattr(runtime.matching, "match_trip", boom)
    result = await process_trip(runtime, trip_id)
    assert result is not None
    assert result["trip"]["status"] == "unmatched"
    assert result["trip"]["road_distance_m"] is None
    assert result["trip"]["matched_polyline6"] is None

    async with runtime.session_factory() as session:
        stored = await session.get(Trip, trip_id)
        assert stored.status == "unmatched"
        assert stored.road_distance_m is None
        assert stored.raw_distance_m and stored.raw_distance_m > 0


async def test_pipeline_keeps_a_raw_trail_without_matching(runtime):
    runtime.options.valhalla_mode = "off"
    device = await _device(runtime, "Trail")
    points = [
        _point(START + index * 4, 57.648 + index * 0.0004, -3.322)
        for index in range(20)
    ]
    result = await ingest_points(runtime, device, points)
    assert result["trips_started"] == 1

    async with runtime.session_factory() as session:
        stored = await session.get(Device, device.id)
        assert stored.trail_json, "raw GPS trail missing"
        assert len(stored.trail_json) >= 2
        assert stored.trail_json[-1][0] == round(stored.trail_json[-1][0], 6)
        assert stored.last_snapped_lat is None
        assert stored.last_snapped_lon is None
        assert stored.last_live_match_ts is not None
    assert device.id not in runtime.road_tasks


async def test_road_lookup_is_suppressed_when_matching_is_off(runtime):
    runtime.options.valhalla_mode = "off"
    device = await _device(runtime, "NoRoad")
    device.last_lat, device.last_lon = 57.70, -3.30
    ds = runtime.state_for(device)
    request_road(runtime, device, ds)
    assert ds.road_wanted is None
    assert device.id not in runtime.road_tasks


def test_local_mode_without_ready_valhalla_finalises_raw_gps(runtime, monkeypatch):
    monkeypatch.delenv("WHEREABOUTS_MATCHING_MODULE", raising=False)
    runtime.user_settings.valhalla_mode = "local"
    runtime.valhalla.ready = False
    options = runtime.options_for(1)
    assert options["valhalla_url"].startswith("http://127.0.0.1:")
    assert runtime.should_run_live_matching(options) is False
    assert runtime.should_run_trip_matching(options) is False


async def test_start_valhalla_respects_options_off(runtime):
    runtime.options.valhalla_mode = "off"
    runtime.user_settings.valhalla_mode = None
    await runtime.start_valhalla()
    assert runtime.valhalla.state == "disabled"
    assert runtime.valhalla.ready is False
