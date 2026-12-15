"""MapManager jobs, catalogue enrichment, PMTiles extraction and the maps API."""
from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from backend import map_manager as mmap
from backend.models import Device, Trip
from backend.security import hash_token

REGION = "europe/great-britain"


def _tar_bytes() -> bytes:
    return b"index.bin" + b"\0" * 512


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _catalog(tar: bytes) -> dict:
    return {
        "schema_version": 1,
        "regions": {
            REGION: {
                "id": REGION,
                "name": "Great Britain",
                "built_at": "2026-01-01T00:00:00Z",
                "compressed_bytes": len(tar),
                "parts": [
                    {
                        "url": "https://host.test/part00",
                        "bytes": len(tar),
                        "sha256": _sha(tar),
                    }
                ],
            }
        },
    }


def _transport(tar: bytes, *, catalog: dict | None = None, state: dict | None = None):
    state = state if state is not None else {"status_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/catalog.json":
            return httpx.Response(200, json=catalog or _catalog(tar))
        if path == "/part00":
            return httpx.Response(200, content=tar)
        if path == "/request":
            return httpx.Response(202, json={"status": "queued", "region_id": REGION})
        if path.startswith("/status/"):
            state["status_calls"] += 1
            return httpx.Response(200, json={"status": "ready", "region": REGION})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


def _prepare(rt, monkeypatch, tar: bytes | None = None) -> bytes:
    tar = tar if tar is not None else _tar_bytes()
    monkeypatch.setenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", "1")
    rt.valhalla.min_tiles_bytes = 32
    rt.settings.options.catalog_url = "https://host.test/catalog.json"
    rt.maps.http_transport = _transport(tar)
    return tar


async def test_capabilities_shape(runtime):
    caps = runtime.maps.capabilities()
    assert set(caps) == {
        "total_ram_gb",
        "available_ram_gb",
        "free_disk_gb",
        "has_valhalla_builder",
        "has_pmtiles_cli",
        "has_zstd",
    }
    assert isinstance(caps["free_disk_gb"], float)
    assert isinstance(caps["has_pmtiles_cli"], bool)


async def test_regions_payload_matches_contract(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    payload = await runtime.maps.regions_payload()
    assert set(payload) == {"regions", "suggested_region_ids", "catalog_error"}
    assert payload["catalog_error"] is None
    item = next(entry for entry in payload["regions"] if entry["id"] == REGION)
    assert set(item) == {
        "id",
        "name",
        "continent",
        "parent",
        "bbox",
        "est_pbf_mb",
        "est_ram_gb",
        "seed_popular",
        "hosted",
        "hosted_bytes",
        "built_at",
        "cloud_status",
        "can_build_locally",
        "local_build_reason",
        "installed_valhalla",
        "installed_pmtiles",
    }
    assert item["hosted"] is True
    assert item["hosted_bytes"] == len(tar)
    assert item["built_at"] == "2026-01-01T00:00:00Z"


async def test_hosted_install_downloads_verifies_and_installs(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    response = await runtime.maps.install_region(REGION, source="hosted")
    assert response["job"]["status"] == "running"
    assert response["job"]["kind"] == "install_region"
    await runtime.maps.wait_for_job()

    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "completed"
    installed = Path(runtime.settings.maps_dir) / "valhalla_tiles.tar"
    assert installed.read_bytes() == tar
    assert runtime.user_settings.installed_valhalla_region == REGION
    assert runtime.user_settings.selected_region_id == REGION
    assert runtime.user_settings.valhalla_mode == "local"


async def test_hosted_install_fails_fast_on_content_length_mismatch(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    expected = len(tar) + 512
    stale = _catalog(tar)
    stale["regions"][REGION]["compressed_bytes"] = expected
    stale["regions"][REGION]["parts"][0]["bytes"] = expected
    state = {"catalog_calls": 0, "part_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/catalog.json":
            state["catalog_calls"] += 1
            return httpx.Response(200, json=stale)
        if request.url.path == "/part00":
            state["part_calls"] += 1
            assert request.headers.get("accept-encoding") == "identity"
            return httpx.Response(200, content=tar)
        return httpx.Response(404)

    runtime.maps.http_transport = httpx.MockTransport(handler)
    await runtime.maps.install_region(REGION, source="hosted")
    await runtime.maps.wait_for_job()
    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "failed", job
    assert "size mismatch" in (job["error"] or "")
    assert state["part_calls"] == 1
    assert state["catalog_calls"] == 2


async def test_hosted_install_refreshes_stale_catalog_and_retries(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    stale = _catalog(tar)
    stale["regions"][REGION]["compressed_bytes"] = len(tar) + 256
    stale["regions"][REGION]["parts"] = [
        {
            "url": "https://host.test/part00",
            "bytes": len(tar) + 256,
            "sha256": _sha(b"stale"),
        }
    ]
    fresh = _catalog(tar)
    fresh["regions"][REGION]["parts"] = [
        {
            "url": "https://host.test/part01",
            "bytes": len(tar),
            "sha256": _sha(tar),
        }
    ]
    state = {"catalog_calls": 0, "part_calls": 0, "paths": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/catalog.json":
            state["catalog_calls"] += 1
            payload = stale if state["catalog_calls"] == 1 else fresh
            return httpx.Response(200, json=payload)
        if request.url.path in ("/part00", "/part01"):
            state["part_calls"] += 1
            state["paths"].append(request.url.path)
            return httpx.Response(200, content=tar)
        return httpx.Response(404)

    runtime.maps.http_transport = httpx.MockTransport(handler)
    await runtime.maps.install_region(REGION, source="hosted")
    await runtime.maps.wait_for_job()
    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "completed", job
    installed = Path(runtime.settings.maps_dir) / "valhalla_tiles.tar"
    assert installed.read_bytes() == tar
    assert state["catalog_calls"] == 2
    assert state["paths"] == ["/part00", "/part01"]


async def test_hosted_part_retries_when_stream_is_truncated(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    state = {"part_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/catalog.json":
            return httpx.Response(200, json=_catalog(tar))
        if request.url.path == "/part00":
            state["part_calls"] += 1
            if state["part_calls"] == 1:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(len(tar))},
                    content=tar[: len(tar) // 2],
                )
            return httpx.Response(200, content=tar)
        return httpx.Response(404)

    runtime.maps.http_transport = httpx.MockTransport(handler)
    await runtime.maps.install_region(REGION, source="hosted")
    await runtime.maps.wait_for_job()
    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "completed", job
    installed = Path(runtime.settings.maps_dir) / "valhalla_tiles.tar"
    assert installed.read_bytes() == tar
    assert state["part_calls"] == 2


async def test_install_rejects_unknown_region_and_concurrent_job(runtime, monkeypatch):
    _prepare(runtime, monkeypatch)
    with pytest.raises(mmap.PreFlightError):
        await runtime.maps.install_region("not/a-region", source="hosted")
    await runtime.maps.install_region(REGION, source="hosted")
    with pytest.raises(mmap.JobConflictError):
        await runtime.maps.install_region(REGION, source="hosted")
    await runtime.maps.wait_for_job()


async def test_cloud_build_requires_explicit_confirmation(runtime, monkeypatch):
    _prepare(runtime, monkeypatch)
    runtime.settings.options.worker_url = "https://worker.test"
    runtime.maps.http_transport = _transport(_tar_bytes(), catalog={"regions": {}})
    with pytest.raises(mmap.CloudConfirmationRequiredError):
        await runtime.maps.install_region(REGION, source="cloud_build")


async def test_cloud_build_polls_then_downloads(runtime, monkeypatch):
    tar = _prepare(runtime, monkeypatch)
    runtime.settings.options.worker_url = "https://worker.test"
    state: dict = {"status_calls": 0}
    runtime.maps.http_transport = _transport(tar, state=state)
    runtime.maps.cloud_poll_interval_s = 0
    await runtime.maps.install_region(
        REGION, source="cloud_build", confirm_cloud_request=True
    )
    await runtime.maps.wait_for_job()
    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "completed", job
    assert state["status_calls"] >= 1
    assert runtime.maps._cloud_status.get(REGION) == "ready"
    assert (Path(runtime.settings.maps_dir) / "valhalla_tiles.tar").read_bytes() == tar


async def test_extract_pmtiles_installs_and_bumps_version(runtime, monkeypatch):
    old_version = runtime.user_settings.pmtiles_version
    runtime.maps.pmtiles_source_url = "https://build.test/today.pmtiles"
    monkeypatch.setattr(mmap.shutil, "which", lambda name: f"/usr/bin/{name}")

    class FakeProc:
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def fake_exec(*cmd, **_kwargs):
        output = Path(cmd[3])
        output.write_bytes(b"PMTILES" + b"x" * 4096)
        return FakeProc()

    monkeypatch.setattr(mmap.asyncio, "create_subprocess_exec", fake_exec)
    response = await runtime.maps.extract_pmtiles(REGION)
    assert response["job"]["kind"] == "extract_pmtiles"
    await runtime.maps.wait_for_job()
    job = runtime.maps.job_dict()
    assert job is not None and job["status"] == "completed", job
    target = Path(runtime.settings.maps_dir) / "region.pmtiles"
    assert target.is_file()
    assert runtime.user_settings.map_mode == "offline"
    assert runtime.user_settings.installed_pmtiles_region == REGION
    assert runtime.user_settings.pmtiles_version == old_version + 1
    assert runtime.effective_pmtiles_path() == target


async def test_uploaded_valhalla_archive_is_installed(runtime, monkeypatch):
    runtime.valhalla.min_tiles_bytes = 32
    monkeypatch.setenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", "1")
    tar = _tar_bytes()

    async def chunks():
        yield tar[:16]
        yield tar[16:]

    result = await runtime.maps.save_uploaded_valhalla(chunks(), "custom-tiles.tar")
    assert result["ok"] is True
    assert result["bytes"] == len(tar)
    installed = Path(runtime.settings.maps_dir) / "valhalla_tiles.tar"
    assert installed.read_bytes() == tar
    assert runtime.user_settings.installed_valhalla_region == "custom"
    assert runtime.user_settings.valhalla_mode == "local"
    assert runtime.maps.job_dict()["status"] == "completed"


async def test_upload_rejects_an_empty_body(runtime, monkeypatch):
    monkeypatch.setenv("WHEREABOUTS_DISABLE_VALHALLA_PROC", "1")

    async def chunks():
        if False:  # pragma: no cover - keeps this an async generator
            yield b""

    with pytest.raises(mmap.PreFlightError):
        await runtime.maps.save_uploaded_valhalla(chunks(), "empty.tar")


async def test_cancel_without_a_job_is_a_no_op(runtime):
    result = await runtime.maps.cancel_job()
    assert result == {"cancelled": False, "job": None}


# -------------------------------------------------------------------- HTTP API


async def test_maps_config_endpoint_never_leaks_the_key(client):
    response = await client["ui"].get("/api/maps/config")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {
        "settings",
        "effective_map_mode",
        "effective_valhalla_mode",
        "valhalla_status",
        "host_capabilities",
        "pending_rematch_count",
        "suggested_regions",
        "catalog_configured",
        "worker_configured",
        "active_job",
        "default_center",
    }

    updated = await client["ui"].put(
        "/api/maps/config",
        json={
            "valhalla_mode": "remote",
            "remote_valhalla_url": "https://valhalla.example",
            "remote_valhalla_api_key": "do-not-leak-me",
        },
    )
    assert updated.status_code == 200
    assert "do-not-leak-me" not in updated.text
    assert updated.json()["settings"]["has_remote_api_key"] is True

    cleared = await client["ui"].put(
        "/api/maps/config", json={"clear_remote_api_key": True}
    )
    assert cleared.json()["settings"]["has_remote_api_key"] is False

    bad = await client["ui"].put("/api/maps/config", json={"valhalla_mode": "nope"})
    assert bad.status_code == 400


async def test_maps_regions_job_and_install_errors(client):
    regions = await client["ui"].get("/api/maps/regions")
    assert regions.status_code == 200
    assert set(regions.json()) == {"regions", "suggested_region_ids", "catalog_error"}

    job = await client["ui"].get("/api/maps/job")
    assert job.json() == {"job": None}

    unknown = await client["ui"].post(
        "/api/maps/install", json={"region_id": "not/a-region", "source": "hosted"}
    )
    assert unknown.status_code == 400

    unavailable = await client["ui"].post(
        "/api/maps/install", json={"region_id": REGION, "source": "auto"}
    )
    assert unavailable.status_code == 400


async def test_maps_upload_route_installs_tiles(client):
    rt = client["rt"]
    rt.valhalla.min_tiles_bytes = 32
    tar = _tar_bytes()
    response = await client["ui"].post(
        "/api/maps/upload-valhalla",
        content=tar,
        headers={"X-Filename": "upload.tar"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["bytes"] == len(tar)

    missing_name = await client["ui"].post("/api/maps/upload-valhalla", content=tar)
    assert missing_name.status_code == 400


async def test_rematch_pending_queues_unmatched_trips(client):
    rt = client["rt"]
    async with rt.session_factory() as session:
        device = Device(name="Rematch", token_hash=hash_token("r"), state="PARKED")
        session.add(device)
        await session.commit()
        await session.refresh(device)
        session.add_all(
            [
                Trip(device_id=device.id, status="unmatched", started_at=1),
                Trip(device_id=device.id, status="match_failed", started_at=2),
                Trip(device_id=device.id, status="completed", started_at=3),
            ]
        )
        await session.commit()

    response = await client["ui"].post("/api/trips/rematch-pending")
    assert response.status_code == 200
    assert response.json() == {"queued": 2}
    queued = []
    while not rt.trip_queue.empty():
        queued.append(rt.trip_queue.get_nowait())
    assert all(job["rematch"] is True for job in queued)
    assert len(queued) == 2


async def test_pmtiles_region_route_serves_the_region_archive(client):
    target = Path(client["rt"].settings.maps_dir) / "region.pmtiles"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(bytes(range(256)) * 4)

    response = await client["ui"].get(
        "/maps/region.pmtiles", headers={"Range": "bytes=0-31"}
    )
    assert response.status_code == 206
    assert len(response.content) == 32
    assert response.headers["content-range"] == f"bytes 0-31/{target.stat().st_size}"


async def test_rematch_returns_409_when_valhalla_off_without_corrupting_unmatched(client):
    rt = client["rt"]
    rt.options.valhalla_mode = "off"
    async with rt.session_factory() as session:
        device = Device(name="OffRematch", token_hash=hash_token("o"), state="PARKED")
        session.add(device)
        await session.commit()
        await session.refresh(device)
        trip = Trip(device_id=device.id, status="unmatched", started_at=10)
        session.add(trip)
        await session.commit()
        await session.refresh(trip)
        trip_id = trip.id

    response = await client["ui"].post(f"/api/trips/{trip_id}/rematch")
    assert response.status_code == 409

    async with rt.session_factory() as session:
        stored = await session.get(Trip, trip_id)
        assert stored is not None
        assert stored.status == "unmatched"


def test_can_build_locally_checks_ram(runtime, monkeypatch):
    monkeypatch.setattr(mmap.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        runtime.maps,
        "capabilities",
        lambda: {
            "total_ram_gb": 4.0,
            "available_ram_gb": 2.0,
            "free_disk_gb": 100.0,
            "has_valhalla_builder": True,
            "has_pmtiles_cli": True,
            "has_zstd": True,
        },
    )
    ok_heavy, reason_heavy = runtime.maps.can_build_locally(
        {"pbf_url": "https://example.test/big.pbf", "est_pbf_mb": 500, "est_ram_gb": 12.0}
    )
    assert ok_heavy is False
    assert reason_heavy is not None and "RAM" in reason_heavy and "local build" in reason_heavy

    ok_small, reason_small = runtime.maps.can_build_locally(
        {"pbf_url": "https://example.test/small.pbf", "est_pbf_mb": 50, "est_ram_gb": 1.5}
    )
    assert ok_small is True
    assert reason_small is None


async def test_regions_payload_clears_building_once_hosted(runtime, monkeypatch):
    _prepare(runtime, monkeypatch)
    runtime.maps._cloud_status[REGION] = "building"
    payload = await runtime.maps.regions_payload()
    item = next(entry for entry in payload["regions"] if entry["id"] == REGION)
    assert item["hosted"] is True
    assert item["cloud_status"] == "ready"
    assert REGION not in runtime.maps._cloud_status


async def test_maps_config_rejects_invalid_urls_and_region(client):
    bad_style = await client["ui"].put(
        "/api/maps/config", json={"online_style_url": "javascript:alert(1)"}
    )
    assert bad_style.status_code == 400

    bad_remote = await client["ui"].put(
        "/api/maps/config", json={"remote_valhalla_url": "ftp://bad"}
    )
    assert bad_remote.status_code == 400

    bad_region = await client["ui"].put(
        "/api/maps/config", json={"selected_region_id": "invalid/region"}
    )
    assert bad_region.status_code == 400
