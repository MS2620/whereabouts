"""Local end-to-end smoke: boot both listeners, POST a synthetic drive, read it back.

Usage (from addons/whereabouts):
    python -m tests.smoke_dual_listener

Uses the deterministic fakes in tests/fakes for the peer-owned matching/HA modules and a
temporary SQLite DB, so it never touches /data or Home Assistant.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

READY = asyncio.Event()


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drive(start_ts: int, count: int = 40) -> dict:
    features = []
    lat = 57.6480
    for i in range(count):
        if i >= 8:
            lat += 0.00025 if i >= 24 else 0.00018
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-3.3220, round(lat, 6)]},
                "properties": {
                    "timestamp": _iso(start_ts + i * 4),
                    "horizontal_accuracy": 8.0,
                    "speed": 0.0 if i < 8 else (16.0 if i >= 24 else 8.0),
                    "motion": ["automotive"] if i >= 8 else ["stationary"],
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _stop_batch(start_ts: int, lat: float, count: int = 40) -> dict:
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-3.3220, round(lat, 6)]},
            "properties": {
                "timestamp": _iso(start_ts + i * 5),
                "horizontal_accuracy": 6.0,
                "speed": 0.0,
                "motion": ["stationary"],
            },
        }
        for i in range(1, count)
    ]
    return {"type": "FeatureCollection", "features": features}


async def _client_flow(ui_base: str, ingest_base: str) -> dict:
    import httpx

    async with httpx.AsyncClient(timeout=20.0) as http:
        # Wait for readiness.
        for _ in range(50):
            try:
                if (await http.get(f"{ui_base}/api/live")).status_code == 200:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)
        else:
            raise SystemExit("UI listener never became ready")

        dev = (await http.post(f"{ui_base}/api/devices", json={"name": "SmokeUser"})).json()
        headers = {"Authorization": f"Bearer {dev['token']}"}

        unauth = await http.post(f"{ingest_base}/ingest/overland", json=_drive(1797287000))
        assert unauth.status_code == 401, unauth.text

        start_ts = 1797287000
        r1 = await http.post(f"{ingest_base}/ingest/overland", json=_drive(start_ts), headers=headers)
        assert r1.status_code == 200, r1.text
        assert r1.json()["trips_started"] == 1, r1.text

        live = (await http.get(f"{ui_base}/api/live")).json()
        assert live["devices"][0]["state"] == "MOVING"
        assert live["devices"][0]["trail"], "live trail missing"
        assert live["devices"][0]["speed_limit_mph"] == 60

        # WebSocket gets a full snapshot on connect.
        import websockets

        ws_url = ui_base.replace("http", "ws") + "/ws"
        async with websockets.connect(ws_url) as ws:
            snapshot = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        assert set(snapshot) == {"devices", "places", "units", "map_config"}

        last_lat = 57.6480 + 32 * 0.00025
        r2 = await http.post(
            f"{ingest_base}/ingest/overland",
            json=_stop_batch(start_ts + 39 * 4, last_lat),
            headers=headers,
        )
        assert r2.json()["trips_finished"] == 1, r2.text

        # Wait for the real worker to finalise the trip.
        trip_id = None
        for _ in range(100):
            trips = (await http.get(f"{ui_base}/api/trips?device_id={dev['id']}")).json()
            if trips and trips[0]["status"] == "completed":
                trip_id = trips[0]["id"]
                break
            await asyncio.sleep(0.1)
        assert trip_id, "trip never finalised"

        detail = (await http.get(f"{ui_base}/api/trips/{trip_id}")).json()
        assert detail["edges"] and detail["points"]
        assert any(p["speed_limit_mph"] for p in detail["points"])

        rematch = await http.post(f"{ui_base}/api/trips/{trip_id}/rematch")
        assert rematch.status_code == 200, rematch.text

        pm = await http.get(f"{ui_base}/gb.pmtiles", headers={"Range": "bytes=0-15"})
        assert pm.status_code == 206 and len(pm.content) == 16

        return {
            "device_id": dev["id"],
            "trip_id": trip_id,
            "road_distance_m": detail["trip"]["road_distance_m"],
            "max_speed_mph": detail["trip"]["max_speed_mph"],
            "events": len(detail["events"]),
            "edges": len(detail["edges"]),
        }


async def main() -> None:
    import uvicorn

    tmp = Path(tempfile.mkdtemp(prefix="whereabouts-smoke-"))
    os.environ["WHEREABOUTS_DATA_DIR"] = str(tmp)
    os.environ["WHEREABOUTS_DB"] = str(tmp / "whereabouts.db")
    os.environ["WHEREABOUTS_STATIC_DIR"] = str(tmp / "static")
    os.environ.setdefault("WHEREABOUTS_MATCHING_MODULE", "tests.fakes.fakematching")
    os.environ.setdefault("WHEREABOUTS_HA_MODULE", "tests.fakes.fakeha")
    os.environ["WHEREABOUTS_VALHALLA_URL"] = "http://127.0.0.1:9"

    static = tmp / "static"
    static.mkdir(parents=True, exist_ok=True)
    (static / "index.html").write_text("<html><body>smoke</body></html>", encoding="utf-8")
    (tmp / "gb.pmtiles").write_bytes(bytes(range(256)) * 64)
    os.environ["WHEREABOUTS_PMTILES_PATH"] = str(tmp / "gb.pmtiles")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backend.config import load_settings
    from backend.db import run_migrations
    from backend.ingest_api import create_ingest_app
    from backend.runtime import Runtime
    from backend.ui_api import create_ui_app
    from backend.worker import worker_loop

    settings = load_settings()
    run_migrations(settings.db_path)
    rt = Runtime(settings)
    await rt.start_zone_sync()

    ui_port, ingest_port = 18099, 18125
    ui = uvicorn.Server(
        uvicorn.Config(create_ui_app(rt), host="127.0.0.1", port=ui_port, log_level="warning")
    )
    ingest = uvicorn.Server(
        uvicorn.Config(
            create_ingest_app(rt), host="127.0.0.1", port=ingest_port, log_level="warning"
        )
    )
    worker = asyncio.create_task(worker_loop(rt))
    servers = [asyncio.create_task(ui.serve()), asyncio.create_task(ingest.serve())]
    print("listeners starting on 18099/18125", flush=True)
    try:
        result = await _client_flow(
            f"http://127.0.0.1:{ui_port}", f"http://127.0.0.1:{ingest_port}"
        )
        print(json.dumps(result, indent=2), flush=True)
    finally:
        ui.should_exit = True
        ingest.should_exit = True
        worker.cancel()
        for task in servers:
            task.cancel()
        await asyncio.gather(*servers, return_exceptions=True)
        await rt.close()


if __name__ == "__main__":
    asyncio.run(main())
