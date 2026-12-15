"""Stand-in for backend.ha that records calls instead of talking to Home Assistant."""
from __future__ import annotations

from typing import Any

ZONES = [
    {"ha_entity_id": "zone.home", "name": "Home", "lat": 57.648, "lon": -3.322, "radius_m": 100},
    {"ha_entity_id": "zone.work", "name": "Work", "lat": 57.66, "lon": -3.30, "radius_m": 120},
]

calls: dict[str, Any] = {"published": [], "events": []}


async def fetch_zones() -> list[dict[str, Any]]:
    return list(ZONES)


async def publish_device(device: dict[str, Any], last_trip: dict[str, Any] | None = None) -> None:
    calls["published"].append({"device": dict(device), "last_trip": last_trip})


async def fire_event(name: str, data: dict[str, Any]) -> None:
    calls["events"].append({"name": name, "data": dict(data)})
