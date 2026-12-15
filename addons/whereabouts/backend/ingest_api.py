"""Token-authenticated ingestion listener (port 8125).

Only POST /ingest/overland, POST /ingest/owntracks and GET /health exist here. No UI routes,
no read/query endpoints. Every POST requires a per-device 256-bit Bearer token, verified in
constant time against every stored hash (see ``store.get_device_by_token``).
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .parsers import parse_overland, parse_owntracks
from .pipeline import ingest_points
from .runtime import Runtime
from .security import extract_bearer
from .store import get_device_by_token

log = logging.getLogger("whereabouts.ingest")

# Overland deletes a batch from the phone only when the reply's "result" is exactly "ok";
# otherwise it re-sends the same oldest points forever and newer ones never arrive. It also
# acts on "set", "geocode" and "error" keys, so never add those to a reply.
OVERLAND_ACK = {"result": "ok"}


def create_ingest_app(rt: Runtime) -> FastAPI:
    app = FastAPI(title="Whereabouts Ingest", docs_url=None, redoc_url=None, openapi_url=None)

    async def _device_for(authorization: str | None):
        """Return (device, error_response)."""
        token = extract_bearer(authorization)
        if not token:
            return None, JSONResponse({"detail": "missing bearer token"}, status_code=401)
        async with rt.session_factory() as session:
            device = await get_device_by_token(session, token)
        if device is None:
            return None, JSONResponse({"detail": "invalid token"}, status_code=401)
        return device, None

    async def _read_payload(request: Request) -> Any:
        raw = await request.body()
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    async def _handle(
        request: Request, authorization: str | None, parser, ack: dict[str, str]
    ) -> Any:
        device, error = await _device_for(authorization)
        if error is not None:
            return error
        payload = await _read_payload(request)
        if payload is None:
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        points = parser(payload)
        if not points:
            if ack:
                # Acknowledged anyway: points we can never use would block the phone's queue.
                log.warning("Overland batch from device %s had no usable points", device.id)
            return JSONResponse({**ack, "stored": 0, "valid": 0, "rejected": 0})
        result = await ingest_points(rt, device, points)
        if result.get("unauthorized"):
            return JSONResponse({"detail": "invalid token"}, status_code=401)
        return JSONResponse({**ack, **result})

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/ingest/overland")
    async def ingest_overland(request: Request, authorization: str | None = Header(default=None)):
        return await _handle(request, authorization, parse_overland, OVERLAND_ACK)

    @app.post("/ingest/owntracks")
    async def ingest_owntracks(request: Request, authorization: str | None = Header(default=None)):
        return await _handle(request, authorization, parse_owntracks, {})

    return app
