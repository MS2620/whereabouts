"""Token-authenticated ingestion listener (port 8125).

Only POST /ingest/overland, POST /ingest/owntracks and GET /health exist here. No UI routes,
no read/query endpoints. Every POST requires the 256-bit token of a device, verified in constant
time against every stored hash (see ``store.get_device_by_token``).
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request

from .models import Device
from .parsers import parse_overland, parse_owntracks
from .pipeline import ingest_points
from .runtime import Runtime
from .security import extract_token
from .store import get_device_by_token

log = logging.getLogger("whereabouts.ingest")

# Overland deletes a batch from the phone only when the reply's "result" is exactly "ok";
# otherwise it re-sends the same oldest points forever and newer ones never arrive. It also
# acts on "set", "geocode" and "error" keys, so never add those to a reply.
OVERLAND_ACK = {"result": "ok"}


def create_ingest_app(rt: Runtime) -> FastAPI:
    app = FastAPI(title="Whereabouts Ingest", docs_url=None, redoc_url=None, openapi_url=None)

    async def _device_for(authorization: str | None) -> Device:
        token = extract_token(authorization)
        if not token:
            raise HTTPException(401, "missing bearer token")
        async with rt.session_factory() as session:
            device = await get_device_by_token(session, token)
        if device is None:
            raise HTTPException(401, "invalid token")
        return device

    def _decode(body: bytes) -> Any:
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            payload = None
        if payload is None:
            raise HTTPException(400, "invalid JSON body")
        return payload

    async def _store(device: Device, points: list[dict[str, Any]]) -> dict[str, Any]:
        if not points:
            return {"stored": 0, "valid": 0, "rejected": 0}
        result = await ingest_points(rt, device, points)
        if result.get("unauthorized"):
            raise HTTPException(401, "invalid token")
        return result

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/ingest/overland")
    async def ingest_overland(request: Request, authorization: str | None = Header(default=None)):
        device = await _device_for(authorization)
        points = parse_overland(_decode(await request.body()))
        if not points:
            # Acknowledged anyway: points we can never use would block the phone's queue.
            log.warning("Overland batch from device %s had no usable points", device.id)
        return {**OVERLAND_ACK, **await _store(device, points)}

    @app.post("/ingest/owntracks")
    async def ingest_owntracks(request: Request, authorization: str | None = Header(default=None)):
        """OwnTracks re-sends a message until it gets a 2xx, so accept those of no use here too."""
        device = await _device_for(authorization)
        body = await request.body()
        if body:  # an empty one clears a contact
            message = _decode(body)
            if isinstance(message, dict) and message.get("_type") == "encrypted":
                log.warning(
                    "OwnTracks on device %s encrypts its messages, so they cannot be read: "
                    "clear the encryption key in the app",
                    device.id,
                )
            await _store(device, parse_owntracks(message))
        return []  # the messages waiting for this phone, as OwnTracks expects

    return app
