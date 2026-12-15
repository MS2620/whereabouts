"""Ingress UI listener (port 8099): live snapshot, WebSocket, trip API, PMTiles, static UI."""
from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from . import regions_catalog as rc
from .geo import encode_polyline6
from .map_manager import (
    CloudConfirmationRequiredError,
    JobConflictError,
    PreFlightError,
)
from .models import Trip
from .runtime import Runtime
from .security import generate_token, hash_token
from .user_settings import (
    APP_SETTING_RANGES,
    UNITS_VALUES,
    UserSettings,
    save_user_settings,
)
from .store import (
    create_device,
    delete_unused_device,
    device_has_associated_data,
    edge_dict,
    event_dict,
    get_device,
    list_devices,
    list_edges,
    list_events,
    list_trips_for_date,
    point_dict,
    rotate_device_token,
    trip_dict,
    trip_points,
)
from .worker import process_trip

log = logging.getLogger("whereabouts.ui")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DeviceCreate(BaseModel):
    name: str


class MapInstallRequest(BaseModel):
    region_id: str
    source: str = "auto"
    also_extract_pmtiles: bool = False
    confirm_cloud_request: bool = False


class MapExtractRequest(BaseModel):
    region_id: str


class MapConfigUpdate(BaseModel):
    map_mode: str | None = None
    online_style_url: str | None = None
    valhalla_mode: str | None = None
    remote_valhalla_url: str | None = None
    remote_valhalla_api_key: str | None = None
    clear_remote_api_key: bool = False
    remote_api_key_mode: str | None = None
    remote_live_matching: bool | None = None
    setup_dismissed: bool | None = None
    selected_region_id: str | None = None


class AppSettingsUpdate(BaseModel):
    units: str | None = None
    speed_tolerance_pct: float | None = None
    speed_tolerance_mph: float | None = None
    trip_dwell_seconds: int | None = None
    zone_dwell_seconds: int | None = None
    harsh_brake_mps2: float | None = None
    rapid_accel_mps2: float | None = None
    reset_all: bool = False


class IngressSourceGuard:
    """Reject UI requests that did not come from Home Assistant Ingress.

    The UI listener (8099) is never published as a host port and has no authentication of
    its own: HA Ingress, which sits in front of it behind HA auth/MFA, is the only access
    control. Home Assistant Core reaches an add-on's Ingress through the Supervisor, whose
    fixed internal address is ``172.30.32.2``. Without this check any other container on
    the internal Supervisor network (or anything that can reach 8099) could read live
    location data and create devices, bypassing HA auth entirely.

    A raw ASGI middleware is used so WebSocket upgrades are guarded too; HTTP-only
    middleware would leave ``/ws`` open.
    """

    def __init__(self, app, trusted_ips: frozenset[str], *, enforce: bool = True) -> None:
        self.app = app
        self.trusted_ips = trusted_ips
        self.enforce = enforce

    async def __call__(self, scope, receive, send):
        if (
            self.enforce
            and self.trusted_ips
            and scope["type"] in ("http", "websocket")
            and not self._is_trusted(scope)
        ):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"detail":"ui listener is only reachable through HA Ingress"}',
                }
            )
            return
        await self.app(scope, receive, send)

    def _is_trusted(self, scope) -> bool:
        client = scope.get("client")
        host = client[0] if client else None
        return bool(host) and host in self.trusted_ips


class IngressPathMiddleware:
    """Strip the HA Ingress prefix (`X-Ingress-Path`) before routing.

    HA forwards both HTTP and WebSocket requests with the ingress prefix still attached, so
    a plain HTTP middleware is not enough: this is a raw ASGI middleware that rewrites the
    scope path for every connection type before the router runs.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            prefix = ""
            for key, value in scope.get("headers") or []:
                if key == b"x-ingress-path":
                    prefix = value.decode("latin-1")
                    break
            if prefix:
                prefix = prefix.rstrip("/")
                path = scope.get("path", "")
                if prefix and path.startswith(prefix):
                    scope = dict(scope)
                    scope["path"] = path[len(prefix):] or "/"
                    raw_path = scope.get("raw_path")
                    if raw_path:
                        raw_prefix = prefix.encode("latin-1")
                        if raw_path.startswith(raw_prefix):
                            scope["raw_path"] = raw_path[len(raw_prefix):] or b"/"
        await self.app(scope, receive, send)


def _trip_detail_payload(trip: Trip, edges, events, points) -> dict[str, Any]:
    detail = trip_dict(trip)
    # Only the trip's own fixes belong in the detail payload. While the trip was FINALISING,
    # the pipeline kept stamping new points with its trip_id, so the parked tail that
    # triggered finalisation (already excluded from every metric by the end trim) would
    # otherwise be plotted by the speed chart and colour the map route at 0 mph.
    if trip.started_at is not None:
        start = int(trip.started_at)
        end = int(trip.ended_at) if trip.ended_at is not None else None
        points = [
            p for p in points
            if p.is_valid
            and int(p.ts_utc) >= start
            and (end is None or int(p.ts_utc) <= end)
        ]
    if not detail.get("matched_polyline6") and points:
        # Fall back to the raw cleaned path so the map always has something to draw.
        detail["matched_polyline6"] = encode_polyline6(
            [[float(p.lat), float(p.lon)] for p in points if p.is_valid]
        )
    return {
        "trip": detail,
        "edges": [edge_dict(e) for e in edges],
        "events": [event_dict(e) for e in events],
        "points": [point_dict(p) for p in points],
    }


def create_ui_app(rt: Runtime) -> FastAPI:
    app = FastAPI(title="Whereabouts", docs_url=None, redoc_url=None, openapi_url=None)
    # Source restriction runs outermost: no other middleware or route should ever see a
    # request that did not arrive from HA Ingress.
    app.add_middleware(
        IngressSourceGuard,
        trusted_ips=rt.settings.ingress_trusted_ips,
        enforce=os.environ.get("WHEREABOUTS_ENFORCE_INGRESS_GUARD", "1") != "0",
    )
    app.add_middleware(IngressPathMiddleware)

    # ---------------------------------------------------------------- live
    @app.get("/api/live")
    async def api_live():
        return await rt.build_snapshot()

    @app.websocket("/ws")
    async def ws_live(websocket: WebSocket):
        snapshot = await rt.build_snapshot()
        await rt.broadcaster.connect(websocket, snapshot)
        try:
            # The UI never sends messages; any receive (including a disconnect) ends the loop.
            while True:
                await websocket.receive()
        except Exception:
            pass
        finally:
            await rt.broadcaster.disconnect(websocket)

    # ---------------------------------------------------------------- trips
    @app.get("/api/trips")
    async def api_trips(device_id: int | None = None, date: str | None = None):
        if date is not None and not DATE_RE.match(date):
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        async with rt.session_factory() as session:
            if device_id is not None:
                device = await get_device(session, device_id)
                if device is None:
                    raise HTTPException(status_code=404, detail="device not found")
                target_ids = [device_id]
            else:
                target_ids = [d.id for d in await list_devices(session)]
            trips: list[Trip] = []
            for did in target_ids:
                if date is not None:
                    trips.extend(await list_trips_for_date(session, did, date))
                else:
                    rows = await session.execute(
                        select(Trip)
                        .where(Trip.device_id == did)
                        .order_by(Trip.started_at.desc())
                        .limit(200)
                    )
                    trips.extend(rows.scalars())
            trips.sort(key=lambda t: t.started_at or 0)
            return [trip_dict(t) for t in trips]

    async def _detail(session, trip_id: int) -> dict[str, Any]:
        trip = await session.get(Trip, trip_id)
        if trip is None:
            raise HTTPException(status_code=404, detail="trip not found")
        edges = await list_edges(session, trip_id)
        events = await list_events(session, trip_id)
        points = await trip_points(session, trip_id)
        return _trip_detail_payload(trip, edges, events, points)

    @app.get("/api/trips/{trip_id}")
    async def api_trip(trip_id: int):
        async with rt.session_factory() as session:
            return await _detail(session, trip_id)

    @app.post("/api/trips/{trip_id}/rematch")
    async def api_rematch(trip_id: int):
        async with rt.session_factory() as session:
            trip = await session.get(Trip, trip_id)
            if trip is None:
                raise HTTPException(status_code=404, detail="trip not found")
        if not rt.should_run_trip_matching(rt.options_for(trip.device_id)):
            raise HTTPException(
                status_code=409,
                detail="Valhalla road matching is not ready — install a region or configure a remote Valhalla server in Maps & Routing",
            )
        result = await process_trip(rt, trip_id, rematch=True)
        if result is None:
            raise HTTPException(status_code=500, detail="match failed")
        async with rt.session_factory() as session:
            return await _detail(session, trip_id)

    @app.post("/api/trips/rematch-pending")
    async def api_rematch_pending():
        async with rt.session_factory() as session:
            rows = await session.execute(
                select(Trip.id)
                .where(Trip.status.in_(("match_failed", "unmatched")))
                .order_by(Trip.started_at)
            )
            trip_ids = [int(trip_id) for trip_id in rows.scalars()]
        for trip_id in trip_ids:
            await rt.trip_queue.put({"trip_id": trip_id, "rematch": True})
        return {"queued": len(trip_ids)}

    # ---------------------------------------------------------------- settings
    @app.get("/api/settings")
    async def api_settings():
        return rt.app_settings_payload()

    @app.put("/api/settings")
    async def api_settings_update(payload: AppSettingsUpdate):
        current = asdict(rt.user_settings)
        if payload.reset_all:
            for key in rt.APP_SETTING_KEYS:
                current[key] = None
        else:
            for key in payload.model_fields_set:
                if key == "reset_all":
                    continue
                val = getattr(payload, key)
                if val is None:
                    current[key] = None
                    continue
                if key == "units":
                    if val not in UNITS_VALUES:
                        raise HTTPException(status_code=400, detail="invalid units")
                    current["units"] = val
                elif key in APP_SETTING_RANGES:
                    if isinstance(val, bool):
                        raise HTTPException(status_code=400, detail=f"invalid {key}")
                    typ, lo, hi = APP_SETTING_RANGES[key]
                    num = float(val)
                    if not math.isfinite(num) or not (lo <= num <= hi):
                        raise HTTPException(
                            status_code=400, detail=f"{key} must be between {lo} and {hi}"
                        )
                    current[key] = int(num) if typ is int else round(num, 2)
        rt.user_settings = UserSettings.from_dict(current)
        rt.save_user_settings()
        await rt.broadcast()
        return rt.app_settings_payload()

    # ---------------------------------------------------------------- maps
    @app.get("/api/maps/config")
    async def api_maps_config():
        return await rt.map_config_full()

    @app.put("/api/maps/config")
    async def api_maps_config_update(payload: MapConfigUpdate):
        current = asdict(rt.user_settings)
        if payload.map_mode is not None:
            if payload.map_mode not in ("online", "offline"):
                raise HTTPException(status_code=400, detail="invalid map_mode")
            current["map_mode"] = payload.map_mode
        if payload.valhalla_mode is not None:
            if payload.valhalla_mode not in ("local", "remote", "off"):
                raise HTTPException(status_code=400, detail="invalid valhalla_mode")
            current["valhalla_mode"] = payload.valhalla_mode
        if payload.remote_api_key_mode is not None:
            if payload.remote_api_key_mode not in ("query_api_key", "bearer", "x_api_key"):
                raise HTTPException(status_code=400, detail="invalid remote_api_key_mode")
            current["remote_api_key_mode"] = payload.remote_api_key_mode
        if payload.clear_remote_api_key:
            current["remote_valhalla_api_key"] = ""
        elif payload.remote_valhalla_api_key is not None:
            supplied = payload.remote_valhalla_api_key.strip()
            if supplied:
                current["remote_valhalla_api_key"] = supplied
        for key in ("online_style_url", "remote_valhalla_url"):
            value = getattr(payload, key)
            if value is not None:
                cleaned = value.strip()
                if cleaned and not cleaned.lower().startswith(("http://", "https://")):
                    raise HTTPException(status_code=400, detail=f"invalid {key}")
                current[key] = cleaned
        if payload.selected_region_id is not None:
            cleaned_region = payload.selected_region_id.strip()
            if cleaned_region and cleaned_region != "custom" and not rc.is_valid_region_id(cleaned_region):
                raise HTTPException(status_code=400, detail="invalid selected_region_id")
            current["selected_region_id"] = cleaned_region or None
        for key in ("remote_live_matching", "setup_dismissed"):
            value = getattr(payload, key)
            if value is not None:
                current[key] = value

        previous_effective = rt.effective_valhalla_mode()
        previous_remote_url = rt.user_settings.remote_valhalla_url
        rt.user_settings = UserSettings.from_dict(current)
        rt.save_user_settings()
        new_effective = rt.effective_valhalla_mode()
        if new_effective != previous_effective or (
            rt.user_settings.remote_valhalla_url != previous_remote_url
        ):
            if new_effective == "local":
                await rt.start_valhalla()
            elif new_effective in ("remote", "off"):
                await rt.valhalla.stop()
        await rt.broadcast()
        return await rt.map_config_full()

    @app.get("/api/maps/regions")
    async def api_maps_regions():
        return await rt.maps.regions_payload()

    @app.post("/api/maps/install")
    async def api_maps_install(payload: MapInstallRequest):
        try:
            return await rt.maps.install_region(
                payload.region_id,
                source=payload.source,
                also_extract_pmtiles=payload.also_extract_pmtiles,
                confirm_cloud_request=payload.confirm_cloud_request,
            )
        except CloudConfirmationRequiredError as exc:
            return JSONResponse(
                {"detail": str(exc), "needs_cloud_confirmation": True}, status_code=409
            )
        except JobConflictError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except (PreFlightError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.post("/api/maps/extract-pmtiles")
    async def api_maps_extract(payload: MapExtractRequest):
        try:
            return await rt.maps.extract_pmtiles(payload.region_id)
        except JobConflictError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except (PreFlightError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.post("/api/maps/upload-valhalla")
    async def api_maps_upload(request: Request):
        filename = (
            request.headers.get("x-filename")
            or request.query_params.get("filename")
            or ""
        ).strip()
        if not filename:
            return JSONResponse({"detail": "filename is required"}, status_code=400)
        try:
            return await rt.maps.save_uploaded_valhalla(request.stream(), filename)
        except JobConflictError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except (PreFlightError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/api/maps/job")
    async def api_maps_job():
        return {"job": rt.maps.job_dict()}

    @app.post("/api/maps/job/cancel")
    async def api_maps_job_cancel():
        return await rt.maps.cancel_job()

    # ---------------------------------------------------------------- devices
    @app.post("/api/devices")
    async def api_create_device(payload: DeviceCreate):
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name required")
        token = generate_token()
        async with rt.ingest_lock:
            async with rt.session_factory() as session:
                try:
                    device = await create_device(session, name, hash_token(token))
                except ValueError:
                    raise HTTPException(status_code=409, detail="device name already exists")
            # SQLite may reuse the id of a just-deleted device; never let the replacement
            # inherit stale in-memory state from its predecessor.
            rt.device_states.pop(device.id, None)
        return JSONResponse(
            {"id": device.id, "token": token}, headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/devices/{device_id}/rotate-token")
    async def api_rotate_device_token(device_id: int):
        token = generate_token()
        async with rt.ingest_lock:
            async with rt.session_factory() as session:
                device = await get_device(session, device_id)
                if device is None:
                    raise HTTPException(status_code=404, detail="device not found")
                await rotate_device_token(session, device, hash_token(token))
        return JSONResponse(
            {"id": device_id, "token": token}, headers={"Cache-Control": "no-store"}
        )

    @app.delete("/api/devices/{device_id}", status_code=204)
    async def api_delete_device(device_id: int):
        async with rt.ingest_lock:
            async with rt.session_factory() as session:
                device = await get_device(session, device_id)
                if device is None:
                    raise HTTPException(status_code=404, detail="device not found")
                if await device_has_associated_data(session, device):
                    raise HTTPException(status_code=409, detail="device has associated data")
                try:
                    await delete_unused_device(session, device)
                except ValueError:
                    raise HTTPException(status_code=409, detail="device has associated data")
            rt.device_states.pop(device_id, None)
        await rt.broadcast()
        return Response(status_code=204)

    # ---------------------------------------------------------------- pmtiles
    def _pmtiles_response(request: Request, path: Path):
        file_size = path.stat().st_size
        range_header = request.headers.get("range")
        base_headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": "application/octet-stream",
            "Cache-Control": "public, max-age=3600",
        }
        if not range_header:
            return FileResponse(path, headers=base_headers)

        match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
        if not match:
            raise HTTPException(status_code=416, detail="invalid range")
        start_s, end_s = match.groups()
        if start_s == "" and end_s == "":
            raise HTTPException(status_code=416, detail="invalid range")
        if start_s == "":
            length = int(end_s)
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
            end = min(end, file_size - 1)
        if start > end or start >= file_size:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
            )
        headers = dict(base_headers)
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        headers["Content-Length"] = str(end - start + 1)

        def _iter_file():
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(_iter_file(), status_code=206, headers=headers)

    @app.get("/maps/region.pmtiles")
    async def region_pmtiles(request: Request):
        path = rt.effective_pmtiles_path()
        if path is None:
            raise HTTPException(status_code=404, detail="region.pmtiles not installed")
        return _pmtiles_response(request, path)

    @app.get("/gb.pmtiles")
    async def gb_pmtiles(request: Request):
        path = rt.effective_pmtiles_path()
        if path is None:
            raise HTTPException(status_code=404, detail="gb.pmtiles not installed")
        return _pmtiles_response(request, path)

    # ---------------------------------------------------------------- static UI
    # Ingestion endpoints live on the 8125 listener only; make that explicit here instead of
    # letting the static mount answer with a misleading 405.
    @app.api_route(
        "/ingest/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
    )
    async def no_ingest_on_ui(path: str):
        raise HTTPException(status_code=404, detail="not found")

    static_dir = Path(rt.settings.static_dir) if rt.settings.static_dir else None
    if static_dir and static_dir.is_dir() and (static_dir / "index.html").exists():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="ui")
    else:

        @app.get("/")
        async def missing_ui():
            return JSONResponse(
                {
                    "status": "Whereabouts backend running",
                    "detail": "frontend build output missing; run npm ci && npm run build",
                }
            )

    return app
