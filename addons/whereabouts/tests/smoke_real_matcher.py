"""End-to-end smoke with the REAL backend.matching and backend.ha-adjacent flow.

Boots both listeners, a synthetic iPhone drives, the real matcher talks to a local stub
Valhalla (via the documented `http_transport` option) and the real worker finalises the trip.

Usage (from addons/whereabouts):
    python -m tests.smoke_real_matcher
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drive(start_ts: int, moving: int = 48, parked: int = 70) -> dict:
    """A ~1 km northbound drive at a steady 30 mph, then a 280 s parked dwell.

    ``parked * 4 s`` must exceed ``trip_dwell_seconds`` (180 s) for the trip to finalise.
    """
    features = []
    lat, lon = 57.6480, -3.3220
    for i in range(6 + moving + parked):
        if i < 6:
            speed = 0.0
        elif i < 6 + moving:
            speed = 13.4  # 30 mph
            lat += 0.00018
        else:
            speed = 0.0  # parked: the dwell timeout finalises the trip
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "timestamp": _iso(start_ts + i * 4),
                    "horizontal_accuracy": 6.0,
                    "speed": speed,
                    "course": 0.0,
                    "motion": ["automotive"] if speed else ["stationary"],
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _stub_valhalla():
    import httpx

    class Stub(httpx.AsyncBaseTransport):
        calls = 0

        async def handle_async_request(self, request):
            Stub.calls += 1
            payload = json.loads(request.content.decode())
            shape = payload.get("shape") or []
            if not isinstance(shape, list) or len(shape) < 2:
                return httpx.Response(400, json={"error": "no shape"})
            from backend.geo import haversine_m, encode_polyline6

            coords = [[p["lat"], p["lon"]] for p in shape]
            total_m = sum(
                haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(coords, coords[1:])
            ) or 1.0
            matched = []
            travelled = 0.0
            for index, p in enumerate(shape):
                if index:
                    travelled += haversine_m(
                        shape[index - 1]["lat"], shape[index - 1]["lon"], p["lat"], p["lon"]
                    )
                matched.append(
                    {
                        "point": {"lat": p["lat"], "lon": p["lon"]},
                        "edge_index": 0,
                        "distance_along_edge": round(min(travelled / total_m, 0.999), 4),
                        "type": "matched",
                    }
                )
            return httpx.Response(
                200,
                json={
                    "shape": encode_polyline6(coords),
                    "edges": [
                        {
                            "names": ["A96"],
                            "length": round(total_m / 1000.0, 4),
                            "speed_limit": 48,  # 30 mph
                            "speed": 64,
                            "road_class": "primary",
                            "way_id": 900001,
                            "begin_shape_index": 0,
                            "end_shape_index": len(coords) - 1,
                        }
                    ],
                    "matched_points": matched,
                },
            )

    return Stub()


async def _flow(ui_base: str, ingest_base: str) -> dict:
    import httpx

    async with httpx.AsyncClient(timeout=30.0) as http:
        for _ in range(50):
            try:
                if (await http.get(f"{ui_base}/api/live")).status_code == 200:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)

        dev = (await http.post(f"{ui_base}/api/devices", json={"name": "RealMatch"})).json()
        headers = {"Authorization": f"Bearer {dev['token']}"}
        start_ts = 1797287000
        r = await http.post(
            f"{ingest_base}/ingest/overland", json=_drive(start_ts), headers=headers
        )
        assert r.status_code == 200, r.text
        assert r.json()["trips_started"] == 1, r.text
        assert r.json()["trips_finished"] == 1, r.text

        trip_id = None
        for _ in range(150):
            trips = (await http.get(f"{ui_base}/api/trips?device_id={dev['id']}")).json()
            if trips and trips[0]["status"] == "completed":
                trip_id = trips[0]["id"]
                break
            await asyncio.sleep(0.1)
        assert trip_id, "trip not finalised by the real matcher"

        detail = (await http.get(f"{ui_base}/api/trips/{trip_id}")).json()
        assert detail["trip"]["road_distance_m"] > 100
        assert detail["edges"][0]["road_name"] == "A96"
        assert detail["edges"][0]["speed_limit_mph"] == 30
        assert detail["trip"]["matched_polyline6"]
        # Every point the matcher saw carries the posted limit (the parked tail that was
        # trimmed off legitimately has none). Check that the matched span is populated.
        with_limit = sum(1 for p in detail["points"] if p["speed_limit_mph"] is not None)
        assert with_limit >= 40, with_limit
        assert all(p["speed_limit_mph"] in (None, 30) for p in detail["points"])
        # End trimming: the parked dwell must not inflate the trip duration.
        assert detail["trip"]["total_duration_s"] <= 220, detail["trip"]["total_duration_s"]
        return {k: detail["trip"][k] for k in ("road_distance_m", "max_speed_mph", "total_duration_s")}


async def main() -> None:
    import httpx
    import uvicorn

    from backend.config import load_settings
    from backend.db import run_migrations
    from backend.ingest_api import create_ingest_app
    from backend.runtime import Runtime
    from backend.ui_api import create_ui_app
    from backend.worker import worker_loop

    tmp = Path(tempfile.mkdtemp(prefix="whereabouts-real-"))
    os.environ["WHEREABOUTS_DATA_DIR"] = str(tmp)
    os.environ["WHEREABOUTS_DB"] = str(tmp / "whereabouts.db")
    os.environ["WHEREABOUTS_STATIC_DIR"] = str(tmp / "static")
    os.environ.pop("WHEREABOUTS_MATCHING_MODULE", None)  # use the real backend.matching
    os.environ["WHEREABOUTS_HA_MODULE"] = "tests.fakes.fakeha"
    (tmp / "static").mkdir()
    (tmp / "static" / "index.html").write_text("<html>x</html>")
    os.environ["WHEREABOUTS_PMTILES_PATH"] = str(tmp / "gb.pmtiles")
    (tmp / "gb.pmtiles").write_bytes(b"x" * 4096)

    settings = load_settings()
    run_migrations(settings.db_path)
    rt = Runtime(settings)
    stub = _stub_valhalla()
    # Inject the stub transport into every matcher call through the documented option.
    original_options_for = rt.options_for

    def with_transport(device_id=None):
        opts = original_options_for(device_id)
        opts["http_transport"] = stub
        opts["places"] = rt.zones_option()
        return opts

    rt.options_for = with_transport  # type: ignore[method-assign]
    await rt.start_zone_sync()

    ui = uvicorn.Server(uvicorn.Config(create_ui_app(rt), host="127.0.0.1", port=19699, log_level="warning"))
    ingest = uvicorn.Server(
        uvicorn.Config(create_ingest_app(rt), host="127.0.0.1", port=19725, log_level="warning")
    )
    worker = asyncio.create_task(worker_loop(rt))
    servers = [asyncio.create_task(ui.serve()), asyncio.create_task(ingest.serve())]
    print("real-matcher smoke: listeners on 19699/19725", flush=True)
    try:
        result = await _flow("http://127.0.0.1:19699", "http://127.0.0.1:19725")
        print(json.dumps({"trip": result, "valhalla_calls": type(stub).calls}, indent=2), flush=True)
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
