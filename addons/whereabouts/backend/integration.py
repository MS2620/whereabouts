"""Thin adapters around the peer-owned `backend.matching` and `backend.ha` modules.

Both modules are implemented by other agents; this file only imports them lazily so the
rest of the backend can be developed and validated before they land. Tests can point
`WHEREABOUTS_MATCHING_MODULE` / `WHEREABOUTS_HA_MODULE` at fake modules.
"""
from __future__ import annotations

import importlib
import logging
import os
from typing import Any

log = logging.getLogger("whereabouts.integration")

MATCHING_DEFAULT = "backend.matching"
HA_DEFAULT = "backend.ha"


def _load(env_key: str, default: str):
    name = os.environ.get(env_key, default)
    return importlib.import_module(name)


class MatchingClient:
    """Delegates to the matching module's async API."""

    def __init__(self) -> None:
        self._module = None

    def module(self):
        if self._module is None:
            self._module = _load("WHEREABOUTS_MATCHING_MODULE", MATCHING_DEFAULT)
            for attr in ("live_match", "match_trip", "locate_road"):
                if not hasattr(self._module, attr):
                    raise RuntimeError(f"matching module missing {attr}()")
        return self._module

    async def live_match(self, points: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
        result = await self.module().live_match(points, options)
        return result or {}

    async def locate_road(self, lat: float, lon: float, options: dict[str, Any]) -> str | None:
        return await self.module().locate_road(lat, lon, options)

    async def match_trip(
        self, points: list[dict[str, Any]], options: dict[str, Any]
    ) -> dict[str, Any]:
        result = await self.module().match_trip(points, options)
        if not isinstance(result, dict):
            raise RuntimeError("match_trip returned a non-dict result")
        return result


class HaClient:
    """Delegates to the HA module; failures are logged and never break ingestion."""

    def __init__(self) -> None:
        self._module = None

    def module(self):
        if self._module is None:
            self._module = _load("WHEREABOUTS_HA_MODULE", HA_DEFAULT)
            for attr in ("fetch_zones", "publish_device", "fire_event"):
                if not hasattr(self._module, attr):
                    raise RuntimeError(f"ha module missing {attr}()")
        return self._module

    async def fetch_zones(self) -> list[dict[str, Any]] | None:
        """Return the HA zones, or ``None`` when HA could not be reached.

        ``None`` (unreachable) is deliberately distinct from ``[]`` (HA reachable but no
        ``zone.*`` entities): the caller must not delete stored places on an outage.
        """
        try:
            zones = await self.module().fetch_zones()
        except Exception as exc:  # pragma: no cover - HA may be unavailable in dev
            log.warning("fetch_zones failed: %s", exc)
            return None
        if zones is None:
            return None
        return list(zones)

    async def publish_device(self, device: dict[str, Any], last_trip: dict[str, Any] | None = None) -> None:
        try:
            await self.module().publish_device(device, last_trip)
        except Exception as exc:  # pragma: no cover
            log.warning("publish_device failed: %s", exc)

    async def fire_event(self, name: str, data: dict[str, Any]) -> None:
        try:
            await self.module().fire_event(name, data)
        except Exception as exc:  # pragma: no cover
            log.warning("fire_event(%s) failed: %s", name, exc)
