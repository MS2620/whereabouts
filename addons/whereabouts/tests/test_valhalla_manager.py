"""Unit tests for Whereabouts 2.0 config, user settings and the Valhalla manager."""
from __future__ import annotations

import asyncio
import json
import math
from dataclasses import fields
from pathlib import Path

import httpx
import pytest
import yaml

from backend.config import Options, Settings, load_options
from backend.user_settings import (
    UserSettings,
    load_user_settings,
    save_user_settings,
)
from backend.valhalla_manager import ValhallaManager


# --------------------------------------------------------------------- config

def test_options_defaults_match_whereabouts_v2():
    opts = Options()
    assert opts.valhalla_mode == "auto"
    assert opts.map_mode == "auto"
    assert opts.valhalla_url == ""
    assert opts.pmtiles_path == "/share/whereabouts/gb.pmtiles"
    assert opts.tiles_tar == ""
    assert opts.server_threads == 2
    assert opts.max_cache_size_mb == 512
    assert opts.catalog_url == "https://github.com/MS2620/whereabouts/releases/download/catalog/regions.json"
    assert opts.worker_url == "https://whereabouts-region-relay.mauro-sousa97.workers.dev/"
    assert opts.units == "imperial"
    assert opts.speed_tolerance_pct == 10.0
    assert opts.speed_tolerance_mph == 2.0
    assert opts.trip_dwell_seconds == 180
    assert opts.zone_dwell_seconds == 90
    assert opts.harsh_brake_mps2 == -3.5
    assert opts.rapid_accel_mps2 == 3.0


def test_options_as_dict_covers_every_field():
    assert set(Options().as_dict()) == {f.name for f in fields(Options)}


def test_load_options_env_overrides(monkeypatch, tmp_path):
    monkeypatch.delenv("WHEREABOUTS_OPTIONS", raising=False)
    monkeypatch.setenv("WHEREABOUTS_VALHALLA_URL", "http://remote:8002")
    monkeypatch.setenv("WHEREABOUTS_PMTILES_PATH", "/maps/x.pmtiles")
    monkeypatch.setenv("WHEREABOUTS_UNITS", "metric")
    monkeypatch.setenv("WHEREABOUTS_VALHALLA_MODE", "remote")
    monkeypatch.setenv("WHEREABOUTS_MAP_MODE", "offline")
    monkeypatch.setenv("WHEREABOUTS_TILES_TAR", "/maps/tiles.tar")
    monkeypatch.setenv("WHEREABOUTS_CATALOG_URL", "http://catalog")
    monkeypatch.setenv("WHEREABOUTS_WORKER_URL", "http://worker")
    opts = load_options(str(tmp_path / "absent.json"))
    assert opts.valhalla_url == "http://remote:8002"
    assert opts.pmtiles_path == "/maps/x.pmtiles"
    assert opts.units == "metric"
    assert opts.valhalla_mode == "remote"
    assert opts.map_mode == "offline"
    assert opts.tiles_tar == "/maps/tiles.tar"
    assert opts.catalog_url == "http://catalog"
    assert opts.worker_url == "http://worker"


def test_load_options_clamps_int_ranges(tmp_path):
    options_file = tmp_path / "options.json"
    options_file.write_text(
        json.dumps({"server_threads": 99, "max_cache_size_mb": 1}), encoding="utf-8"
    )
    opts = load_options(str(options_file))
    assert opts.server_threads == 4
    assert opts.max_cache_size_mb == 256
    options_file.write_text(
        json.dumps({"server_threads": 0, "max_cache_size_mb": 99999}), encoding="utf-8"
    )
    opts = load_options(str(options_file))
    assert opts.server_threads == 1
    assert opts.max_cache_size_mb == 2048


def test_load_options_normalises_list_schemas(tmp_path):
    options_file = tmp_path / "options.json"
    options_file.write_text(
        json.dumps(
            {
                "units": ["metric"],
                "valhalla_mode": ["local"],
                "map_mode": ["offline"],
            }
        ),
        encoding="utf-8",
    )
    opts = load_options(str(options_file))
    assert opts.units == "metric"
    assert opts.valhalla_mode == "local"
    assert opts.map_mode == "offline"
    options_file.write_text(
        json.dumps(
            {"units": ["bogus"], "valhalla_mode": ["nope"], "map_mode": ["bogus"]}
        ),
        encoding="utf-8",
    )
    opts = load_options(str(options_file))
    assert opts.units == "imperial"
    assert opts.valhalla_mode == "auto"
    assert opts.map_mode == "auto"


def test_settings_maps_and_user_settings_paths(tmp_path):
    settings = Settings(data_dir=str(tmp_path))
    assert settings.maps_dir == str(tmp_path / "maps")
    assert settings.user_settings_path == str(tmp_path / "whereabouts_settings.json")


# -------------------------------------------------------------- user settings

def test_user_settings_defaults_are_strict():
    s = UserSettings()
    assert s.map_mode is None
    assert s.valhalla_mode is None
    assert s.remote_api_key_mode == "query_api_key"
    assert s.remote_live_matching is False
    assert s.pmtiles_version == 1
    assert s.setup_dismissed is False
    assert s.units is None
    assert s.speed_tolerance_pct is None
    assert s.speed_tolerance_mph is None
    assert s.trip_dwell_seconds is None
    assert s.zone_dwell_seconds is None
    assert s.harsh_brake_mps2 is None
    assert s.rapid_accel_mps2 is None


def test_user_settings_round_trip(tmp_path):
    path = tmp_path / "s.json"
    original = UserSettings(
        map_mode="offline",
        online_style_url="https://tiles.example/style.json",
        valhalla_mode="remote",
        remote_valhalla_url="https://valhalla.example",
        remote_valhalla_api_key="secret-key",
        remote_api_key_mode="bearer",
        remote_live_matching=False,
        selected_region_id="europe/great-britain",
        installed_valhalla_region="europe/great-britain",
        installed_pmtiles_region="europe/great-britain",
        pmtiles_version=3,
        setup_dismissed=True,
        units="metric",
        speed_tolerance_pct=15.0,
        speed_tolerance_mph=3.0,
        trip_dwell_seconds=240,
        zone_dwell_seconds=60,
        harsh_brake_mps2=-4.2,
        rapid_accel_mps2=4.5,
    )
    save_user_settings(path, original)
    assert load_user_settings(path) == original


def test_user_settings_corrupt_json_falls_back(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert load_user_settings(path) == UserSettings()
    assert load_user_settings(tmp_path / "missing.json") == UserSettings()


def test_user_settings_invalid_values_fall_back(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "map_mode": "bogus",
                "valhalla_mode": "bogus",
                "remote_api_key_mode": "bogus",
                "remote_live_matching": "yes",
                "pmtiles_version": -5,
                "selected_region_id": 42,
                "online_style_url": 99,
                "units": "furlongs",
                "speed_tolerance_pct": -1,
                "speed_tolerance_mph": "bad",
                "trip_dwell_seconds": True,
                "zone_dwell_seconds": 5,
                "harsh_brake_mps2": -0.5,
                "rapid_accel_mps2": 99.0,
            }
        ),
        encoding="utf-8",
    )
    s = load_user_settings(path)
    assert s.map_mode is None
    assert s.valhalla_mode is None
    assert s.remote_api_key_mode == "query_api_key"
    assert s.remote_live_matching is False
    assert s.pmtiles_version == 1
    assert s.selected_region_id is None
    assert s.online_style_url == ""
    assert s.units is None
    assert s.speed_tolerance_pct is None
    assert s.speed_tolerance_mph is None
    assert s.trip_dwell_seconds is None
    assert s.zone_dwell_seconds is None
    assert s.harsh_brake_mps2 is None
    assert s.rapid_accel_mps2 is None

    nan_settings = UserSettings.from_dict(
        {"harsh_brake_mps2": math.nan, "trip_dwell_seconds": 9999}
    )
    assert nan_settings.harsh_brake_mps2 is None
    assert nan_settings.trip_dwell_seconds is None


def test_public_dict_redacts_api_key():
    s = UserSettings(remote_valhalla_api_key="super-secret")
    public = s.public_dict()
    assert "remote_valhalla_api_key" not in public
    assert public["has_remote_api_key"] is True
    assert UserSettings().public_dict()["has_remote_api_key"] is False
    assert "has_remote_api_key" in public
    assert public["remote_live_matching"] is False


# ----------------------------------------------------------- valhalla manager

def _manager(tmp_path, **kwargs):
    data_dir = tmp_path / "data"
    maps_dir = tmp_path / "maps"
    data_dir.mkdir(exist_ok=True)
    maps_dir.mkdir(exist_ok=True)
    kwargs.setdefault("min_tiles_bytes", 16)
    return ValhallaManager(
        data_dir=str(data_dir), maps_dir=str(maps_dir), **kwargs
    )


def _write_tar(path, *, indexed: bool = True, size: int = 4096):
    path.parent.mkdir(parents=True, exist_ok=True)
    head = b"index.bin" if indexed else b"not-an-index"
    path.write_bytes(head + b"\x00" * max(0, size - len(head)))


def test_resolve_tiles_path_priority(tmp_path):
    mgr = _manager(
        tmp_path,
        configured_tiles_tar=str(tmp_path / "configured.tar"),
        legacy_tiles_tar=str(tmp_path / "legacy.tar"),
    )
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    _write_tar(tmp_path / "configured.tar")
    _write_tar(tmp_path / "legacy.tar")
    assert mgr.resolve_tiles_path() == mgr.maps_dir / "valhalla_tiles.tar"

    (mgr.maps_dir / "valhalla_tiles.tar").unlink()
    assert mgr.resolve_tiles_path() == tmp_path / "configured.tar"

    (tmp_path / "configured.tar").unlink()
    assert mgr.resolve_tiles_path() == tmp_path / "legacy.tar"


def test_resolve_tiles_path_ignores_small_files(tmp_path):
    mgr = _manager(tmp_path, configured_tiles_tar=str(tmp_path / "tiny.tar"))
    (tmp_path / "tiny.tar").write_bytes(b"x")
    assert mgr.resolve_tiles_path() is None
    _write_tar(tmp_path / "tiny.tar")
    assert mgr.resolve_tiles_path() == tmp_path / "tiny.tar"


def test_validate_tiles_tar(tmp_path):
    mgr = _manager(tmp_path)
    assert mgr.validate_tiles_tar(tmp_path / "nope.tar") == (False, "tiles file not found")
    small = tmp_path / "small.tar"
    small.write_bytes(b"tiny")
    ok, reason = mgr.validate_tiles_tar(small)
    assert ok is False and "too small" in reason

    indexed = tmp_path / "indexed.tar"
    _write_tar(indexed, indexed=True)
    assert mgr.validate_tiles_tar(indexed) == (True, "ok")

    unindexed = tmp_path / "unindexed.tar"
    _write_tar(unindexed, indexed=False)
    assert mgr.validate_tiles_tar(unindexed) == (True, "missing index.bin (slower startup)")


def test_generate_config_python_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.valhalla_manager.shutil.which", lambda _name: None)
    mgr = _manager(tmp_path, server_threads=3, max_cache_size_mb=256, listen_port=8123)
    tiles = tmp_path / "tiles.tar"
    _write_tar(tiles)
    cfg_path = mgr.generate_config(tiles)
    assert cfg_path == mgr.data_dir / "valhalla.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["mjolnir"]["tile_dir"] == ""
    assert data["mjolnir"]["tile_extract"] == str(tiles)
    assert data["mjolnir"]["max_cache_size"] == 256 * 1024 * 1024
    assert data["mjolnir"]["global_synchronized_cache"] is True
    assert data["mjolnir"]["concurrency"] == 3
    assert data["mjolnir"]["admin"] == ""
    assert data["mjolnir"]["timezone"] == ""
    assert data["mjolnir"]["landmarks"] == ""
    assert data["additional_data"]["elevation"] == ""
    assert data["loki"]["actions"] == ["trace_attributes", "trace_route", "locate", "status"]
    assert data["meili"]["default"]["search_radius"] == 50
    assert data["service_limits"]["trace"]["max_shape"] == 16000
    assert data["service_limits"]["trace"]["max_distance"] == 500000.0
    assert data["service_limits"]["status"]["allow_verbose"] is True
    assert data["httpd"]["service"]["listen"] == "tcp://127.0.0.1:8123"


@pytest.mark.anyio
async def test_start_no_tiles_sets_state(tmp_path, monkeypatch):
    monkeypatch.delenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", raising=False)
    mgr = _manager(tmp_path)
    await mgr.start()
    assert mgr.state == "no_tiles"
    assert mgr.ready is False
    assert mgr.status_dict()["tiles_path"] is None


@pytest.mark.anyio
async def test_start_binary_missing_sets_state(tmp_path, monkeypatch):
    monkeypatch.delenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", raising=False)
    monkeypatch.setattr("backend.valhalla_manager.shutil.which", lambda _name: None)
    mgr = _manager(tmp_path)
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    await mgr.start()
    assert mgr.state == "binary_missing"
    assert mgr.ready is False


@pytest.mark.anyio
async def test_start_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", "1")
    mgr = _manager(tmp_path)
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    await mgr.start()
    assert mgr.state == "disabled"
    assert mgr.ready is False


@pytest.mark.anyio
async def test_check_health_uses_transport(tmp_path):
    def ok(request):
        assert request.url.path == "/status"
        return httpx.Response(200, json={"status": "ok"})

    mgr = _manager(tmp_path, http_transport=httpx.MockTransport(ok))
    assert await mgr.check_health() is True

    bad = _manager(
        tmp_path, http_transport=httpx.MockTransport(lambda _r: httpx.Response(500))
    )
    assert await bad.check_health() is False

    def boom(request):
        raise httpx.ConnectError("down", request=request)

    down = _manager(tmp_path, http_transport=httpx.MockTransport(boom))
    assert await down.check_health() is False


class _FakeProc:
    def __init__(self) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.mark.anyio
async def test_start_and_stop_with_mocked_subprocess(tmp_path, monkeypatch):
    monkeypatch.delenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", raising=False)
    monkeypatch.setattr(
        "backend.valhalla_manager.shutil.which",
        lambda name: "/usr/bin/" + name,
    )
    proc = _FakeProc()
    spawned: list[tuple] = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    mgr = _manager(
        tmp_path, http_transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    )
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    await mgr.start()

    assert mgr.state == "ready"
    assert mgr.ready is True
    assert spawned and spawned[0][0] == "/usr/bin/valhalla_service"
    assert spawned[0][2] == str(mgr.server_threads)
    assert mgr.status_dict()["pid"] == 4242

    await mgr.stop()
    assert mgr.state == "stopped"
    assert mgr.ready is False
    assert proc.terminated is True
    assert mgr.status_dict()["pid"] is None


@pytest.mark.anyio
async def test_reload_restarts_service(tmp_path, monkeypatch):
    monkeypatch.delenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", raising=False)
    monkeypatch.setattr(
        "backend.valhalla_manager.shutil.which", lambda name: "/usr/bin/" + name
    )
    procs: list[_FakeProc] = []

    async def fake_exec(*args, **kwargs):
        p = _FakeProc()
        procs.append(p)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    mgr = _manager(
        tmp_path, http_transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    )
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    await mgr.start()
    assert len(procs) == 1
    await mgr.reload()
    assert len(procs) == 2
    assert mgr.state == "ready"
    assert procs[0].terminated is True
    await mgr.stop()


def test_status_dict_shape(tmp_path):
    mgr = _manager(tmp_path)
    _write_tar(mgr.maps_dir / "valhalla_tiles.tar")
    mgr.tiles_path = mgr.maps_dir / "valhalla_tiles.tar"
    status = mgr.status_dict()
    assert set(status) == {"state", "ready", "url", "tiles_path", "tiles_bytes", "error", "pid"}
    assert status["url"] == "http://127.0.0.1:8002"
    assert status["tiles_bytes"] == 4096
    assert status["pid"] is None


# ------------------------------------------------------------ legacy fallbacks

def test_load_settings_falls_back_to_legacy_roadtrack_db(tmp_path, monkeypatch):
    from backend.config import load_settings

    monkeypatch.setenv("WHEREABOUTS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WHEREABOUTS_OPTIONS", str(tmp_path / "absent_options.json"))
    monkeypatch.delenv("WHEREABOUTS_DB", raising=False)

    legacy_db = tmp_path / "roadtrack.db"
    legacy_db.write_bytes(b"legacy")

    settings = load_settings()
    assert settings.db_path == str(legacy_db)

    new_db = tmp_path / "whereabouts.db"
    new_db.write_bytes(b"new")
    settings_new = load_settings()
    assert settings_new.db_path == str(new_db)


async def test_runtime_loads_legacy_roadtrack_settings(tmp_path):
    from backend.db import run_migrations
    from backend.runtime import Runtime

    db_path = tmp_path / "whereabouts.db"
    run_migrations(str(db_path))
    legacy_settings = tmp_path / "roadtrack_settings.json"
    legacy_settings.write_text(
        json.dumps({
            "map_mode": "online",
            "selected_region_id": "europe/portugal",
            "setup_dismissed": True,
        }),
        encoding="utf-8",
    )

    rt = Runtime(Settings(data_dir=str(tmp_path), db_path=str(db_path), options=Options()))
    try:
        assert rt.user_settings.map_mode == "online"
        assert rt.user_settings.selected_region_id == "europe/portugal"
        assert rt.user_settings.setup_dismissed is True
        rt.save_user_settings()
        assert (tmp_path / "whereabouts_settings.json").is_file()
    finally:
        await rt.close()


async def test_effective_pmtiles_path_falls_back_to_legacy_roadtrack_path(tmp_path, monkeypatch):
    import backend.runtime as rt_mod
    from backend.db import run_migrations

    new_pmtiles = tmp_path / "whereabouts" / "gb.pmtiles"
    legacy_pmtiles = tmp_path / "roadtrack" / "gb.pmtiles"
    legacy_pmtiles.parent.mkdir(parents=True, exist_ok=True)
    legacy_pmtiles.write_bytes(b"pmtiles-legacy")

    monkeypatch.setattr(rt_mod, "DEFAULT_PMTILES_PATH", str(new_pmtiles))
    monkeypatch.setattr(rt_mod, "LEGACY_PMTILES_PATH", str(legacy_pmtiles))

    db_path = tmp_path / "whereabouts.db"
    run_migrations(str(db_path))
    rt = rt_mod.Runtime(
        Settings(
            data_dir=str(tmp_path),
            db_path=str(db_path),
            options=Options(pmtiles_path=str(new_pmtiles)),
        )
    )
    try:
        assert rt.effective_pmtiles_path() == legacy_pmtiles
        new_pmtiles.parent.mkdir(parents=True, exist_ok=True)
        new_pmtiles.write_bytes(b"pmtiles-new")
        assert rt.effective_pmtiles_path() == new_pmtiles
    finally:
        await rt.close()


# --------------------------------------------------- HA config & translations

def test_addon_config_and_translations_match():
    addon_dir = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((addon_dir / "config.yaml").read_text(encoding="utf-8"))
    translations = yaml.safe_load(
        (addon_dir / "translations" / "en.yaml").read_text(encoding="utf-8")
    )

    options = config["options"]
    schema = config["schema"]
    ports = config["ports"]

    assert set(options) <= set(schema)
    assert all(str(val).endswith("?") for val in schema.values())
    assert "valhalla_url" not in options
    assert "tiles_tar" not in options

    cfg_tr = translations["configuration"]
    for key in schema:
        entry = cfg_tr[key]
        assert isinstance(entry, dict)
        assert isinstance(entry.get("name"), str) and entry["name"].strip()
        assert isinstance(entry.get("description"), str) and entry["description"].strip()

    net_tr = translations["network"]
    for port in ports:
        desc = net_tr[port]
        assert isinstance(desc, str) and desc.strip()


