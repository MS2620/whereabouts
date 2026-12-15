"""Home Assistant integration for the Whereabouts backend.

Public API (every call is best-effort: Home Assistant, the Supervisor or the
optional MQTT broker being unavailable never raises, so ingestion and the trip
state machine keep running):

- :func:`fetch_zones` -- read ``zone.*`` states through the Supervisor core API
  and return p8 ``places`` dicts for the backend's periodic zone sync.
- :func:`fire_event` -- fire a ``whereabouts_*`` event on the HA event bus.
- :func:`publish_device` -- publish MQTT Discovery entities and their current
  state: ``device_tracker.whereabouts_<person>``,
  ``sensor.whereabouts_<person>_current_road`` and
  ``sensor.whereabouts_<person>_last_trip``.

Conventions: timestamps are UTC Unix seconds (integers), ids are integers,
zone results are decoded JSON-ready dicts, and the backend owns all scheduling,
place transitions and trip state. This module only talks to Home Assistant.

Supervisor access uses ``SUPERVISOR_TOKEN`` against ``http://supervisor``.
MQTT broker settings come from Supervisor service discovery
(``GET /services/mqtt``) for the optional Mosquitto add-on (``mqtt:want``).
The token and broker credentials are never logged and never included in any
published payload or return value.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import ssl
import time
import unicodedata
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

import aiomqtt
import httpx

__all__ = ["fetch_zones", "publish_device", "fire_event"]

log = logging.getLogger("whereabouts.ha")

_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_MQTT_TIMEOUT = 10.0
_METRES_PER_MILE = 1609.344
_DEFAULT_ZONE_RADIUS_M = 100.0
_BROKER_TTL_SECONDS = 300.0
_BROKER_RETRY_SECONDS = 60.0
_DISCOVERY_TTL_SECONDS = 600.0
_DEFAULT_DISCOVERY_PREFIX = "homeassistant"
_STATE_TOPIC_ROOT = "whereabouts"
_MQTT_CLIENT_ID = "whereabouts-ha"
_EVENT_NAME_RE = re.compile(r"[^a-z0-9_]+")
_PLACE_ID_BASE = 1_000_000_000
_PLACE_ID_SPAN = 1_000_000_000

# One in-flight MQTT session at a time: publish_device may be called from the
# live-tracking worker while the place worker is also pushing a state. The lock
# is scoped to the running event loop (asyncio primitives must not be shared
# across loops, which would break per-test loops in the test suite).
_publish_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
_broker_cache: tuple[float, "_MqttBroker | None"] | None = None
_discovery_sent: dict[str, float] = {}


def _publish_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _publish_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _publish_locks[loop] = lock
    return lock


@dataclass(frozen=True)
class _MqttBroker:
    """Supervisor-discovered broker settings (never repr the password)."""

    hostname: str
    port: int
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    tls: bool = False


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _supervisor_token() -> str:
    return (os.environ.get("SUPERVISOR_TOKEN") or "").strip()


def _core_api_base() -> str:
    base = (os.environ.get("WHEREABOUTS_HA_URL") or "http://supervisor/core").rstrip("/")
    if base.endswith("/api"):
        return base
    return base + "/api"


def _supervisor_root() -> str:
    base = (
        os.environ.get("WHEREABOUTS_SUPERVISOR_URL")
        or os.environ.get("WHEREABOUTS_HA_URL")
        or "http://supervisor/core"
    ).rstrip("/")
    if base.endswith("/api"):
        base = base[:-4]
    if base.endswith("/core"):
        base = base[:-5]
    return base or "http://supervisor"


def _client(base_url: str) -> httpx.AsyncClient:
    """Supervisor HTTP client. The bearer token stays in the header only."""

    return httpx.AsyncClient(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {_supervisor_token()}",
            "Accept": "application/json",
        },
        timeout=_HTTP_TIMEOUT,
        follow_redirects=False,
    )


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read a key from a mapping or attribute from an ORM/dataclass object."""

    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    try:
        return getattr(obj, key, default)
    except Exception:  # noqa: BLE001 - e.g. a detached SQLAlchemy instance
        return default


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value: Any) -> int | None:
    number = _as_float(value)
    return None if number is None else int(number)


def _utc_seconds(value: Any) -> int | None:
    """Normalise a timestamp to integer UTC Unix seconds."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = _as_float(value)
        return None if number is None else int(number)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    if isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        return int(moment.timestamp())
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(float(text))
        except ValueError:
            pass
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    return None


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return _utc_seconds(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _json_payload(value: Any) -> bytes:
    value = _json_safe(value)
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=_json_default,
    ).encode("utf-8")


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats with null so every payload is strict JSON."""

    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _decode_json(value: Any) -> Any:
    """Return decoded JSON for a TEXT/JSON column, leaving other values as-is."""

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return value
    return value


def _slugify(value: Any, fallback: str) -> str:
    text = _clean_str(value) or ""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return text or fallback


def _place_state_name(place: Any) -> str:
    """HA device_tracker state: ``home``, ``not_home`` or a zone's name.

    HA matches ``home``/``not_home`` exactly and shows any other value as the
    location name, so a place is published by its friendly name (``Home``
    becomes ``home``) and never by a slug.
    """

    name = _clean_str(place)
    if not name:
        return "not_home"
    if name.casefold() == "home":
        return "home"
    # Strip control characters so the payload stays a single clean state value.
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:255] or "not_home"


def _stable_place_id(entity_id: str) -> int:
    """Deterministic synthetic p8 place id for an HA zone.

    HA zones have no integer id. The id is stable across restarts and lives in
    the high range so it cannot collide with the autoincrementing ``places.id``
    values used for custom places; the backend keeps syncing on
    ``ha_entity_id``.
    """

    checksum = zlib.crc32(entity_id.encode("utf-8")) & 0xFFFFFFFF
    return _PLACE_ID_BASE + checksum % _PLACE_ID_SPAN


# ---------------------------------------------------------------------------
# HA Zones -> p8 places
# ---------------------------------------------------------------------------


async def fetch_zones() -> list[dict[str, Any]] | None:
    """Fetch HA ``zone.*`` states as p8 ``places`` dicts.

    Each dict has ``id``, ``source`` (always ``"ha_zone"``), ``ha_entity_id``,
    ``name``, ``lat``, ``lon``, ``radius_m`` and ``icon``. Results are sorted
    by entity id for deterministic syncs. Returns an empty list only when HA was
    reached but has no zones; returns ``None`` when the Supervisor API is
    unavailable or no token is configured. The caller relies on that
    distinction so an HA outage cannot be mistaken for "all zones deleted".
    Never raises for a transport/availability problem.
    """

    if not _supervisor_token():
        log.warning("Zone sync skipped: SUPERVISOR_TOKEN is not set")
        return None
    try:
        async with _client(_core_api_base()) as client:
            response = await client.get("/states")
    except Exception as exc:  # noqa: BLE001 - any transport failure is non-fatal
        log.warning("Zone sync skipped: Supervisor API unavailable (%s)", type(exc).__name__)
        return None
    if response.status_code != 200:
        log.warning("Zone sync skipped: Supervisor API returned HTTP %s", response.status_code)
        return None
    try:
        payload = response.json()
    except ValueError:
        log.warning("Zone sync skipped: Supervisor API returned invalid JSON")
        return None
    if not isinstance(payload, list):
        return None

    places: list[dict[str, Any]] = []
    for state in payload:
        if not isinstance(state, Mapping):
            continue
        entity_id = _clean_str(state.get("entity_id"))
        if not entity_id or not entity_id.startswith("zone.") or len(entity_id) <= len("zone."):
            continue
        attributes = state.get("attributes")
        if not isinstance(attributes, Mapping):
            continue
        lat = _as_float(attributes.get("latitude"))
        lon = _as_float(attributes.get("longitude"))
        if lat is None or lon is None or not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
            continue
        radius = _as_float(attributes.get("radius"))
        if radius is None or radius <= 0:
            radius = _DEFAULT_ZONE_RADIUS_M

        name = _clean_str(attributes.get("friendly_name"))
        if name is None:
            name = entity_id.split(".", 1)[1].replace("_", " ").title()
        icon = _clean_str(attributes.get("icon"))

        places.append(
            {
                "id": _stable_place_id(entity_id),
                "source": "ha_zone",
                "ha_entity_id": entity_id,
                "name": name,
                "lat": lat,
                "lon": lon,
                "radius_m": radius,
                "icon": icon,
            }
        )

    places.sort(key=lambda place: place["ha_entity_id"])
    return places


# ---------------------------------------------------------------------------
# HA events
# ---------------------------------------------------------------------------


def _event_name(name: Any) -> str:
    text = _clean_str(name) or ""
    if not text:
        return ""
    return _EVENT_NAME_RE.sub("_", text.casefold()).strip("_")


async def fire_event(name: str, data: Mapping[str, Any] | None = None) -> bool:
    """Fire an event (``whereabouts_trip_started`` etc.) on the HA event bus.

    ``data`` must be a JSON-serialisable mapping; timestamps should already be
    integer UTC Unix seconds. Returns ``True`` when HA accepted the event and
    ``False`` when it was not delivered (no token, API unavailable, rejected).
    """

    event_name = _event_name(name)
    if not event_name:
        log.warning("HA event skipped: invalid event name")
        return False
    if data is not None and not isinstance(data, Mapping):
        raise TypeError("fire_event data must be a mapping")
    if not _supervisor_token():
        log.debug("HA event %s skipped: SUPERVISOR_TOKEN is not set", event_name)
        return False

    body = _json_payload(dict(data) if data else {})
    try:
        async with _client(_core_api_base()) as client:
            response = await client.post(
                f"/events/{event_name}",
                content=body,
                headers={"Content-Type": "application/json"},
            )
    except Exception as exc:  # noqa: BLE001 - any transport failure is non-fatal
        log.warning("HA event %s not delivered (%s)", event_name, type(exc).__name__)
        return False

    if response.status_code >= 400:
        log.warning("HA event %s rejected (HTTP %s)", event_name, response.status_code)
        return False
    return True


# ---------------------------------------------------------------------------
# Supervisor MQTT service discovery
# ---------------------------------------------------------------------------


async def _fetch_broker() -> _MqttBroker | None:
    if not _supervisor_token():
        return None
    try:
        async with _client(_supervisor_root()) as client:
            response = await client.get("/services/mqtt")
    except Exception as exc:  # noqa: BLE001 - any transport failure is non-fatal
        log.debug("MQTT broker discovery unavailable (%s)", type(exc).__name__)
        return None
    if response.status_code != 200:
        log.debug("MQTT broker discovery returned HTTP %s", response.status_code)
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        return None
    hostname = _clean_str(data.get("host"))
    if hostname is None:
        return None
    port = _as_int(data.get("port")) or 1883
    if not 1 <= port <= 65535:
        port = 1883
    username = _clean_str(data.get("username"))
    password = data.get("password")
    password = password if isinstance(password, str) and password else None
    ssl_flag = data.get("ssl")
    if isinstance(ssl_flag, str):
        tls = ssl_flag.strip().casefold() in {"1", "true", "yes", "on"}
    else:
        tls = bool(ssl_flag)
    return _MqttBroker(
        hostname=hostname,
        port=port,
        username=username,
        password=password,
        tls=tls,
    )


async def _discover_broker() -> _MqttBroker | None:
    global _broker_cache
    now = time.monotonic()
    if _broker_cache is not None and now < _broker_cache[0]:
        return _broker_cache[1]
    broker = await _fetch_broker()
    ttl = _BROKER_TTL_SECONDS if broker is not None else _BROKER_RETRY_SECONDS
    _broker_cache = (now + ttl, broker)
    return broker


def _mqtt_client(broker: _MqttBroker) -> aiomqtt.Client:
    kwargs: dict[str, Any] = {
        "hostname": broker.hostname,
        "port": broker.port,
        "username": broker.username,
        "password": broker.password,
        "identifier": _MQTT_CLIENT_ID,
        "timeout": _MQTT_TIMEOUT,
    }
    if broker.tls:
        kwargs["tls_context"] = ssl.create_default_context()
    return aiomqtt.Client(**kwargs)


# ---------------------------------------------------------------------------
# MQTT Discovery payloads
# ---------------------------------------------------------------------------


def _discovery_prefix() -> str:
    prefix = (os.environ.get("WHEREABOUTS_MQTT_DISCOVERY_PREFIX") or "").strip().strip("/")
    return prefix or _DEFAULT_DISCOVERY_PREFIX


def _device_info(device: Any, slug: str) -> dict[str, Any]:
    name = _clean_str(_get(device, "name")) or slug.replace("_", " ").title()
    return {
        "identifiers": [f"whereabouts_{slug}"],
        "name": name,
        "manufacturer": "Whereabouts",
        "model": "Whereabouts GPS",
    }


def _tracker_state(device: Any) -> str:
    # A car only passes through a zone, so report one once it has stopped there. Someone on
    # foot is there as soon as they walk in. HA expects a zone name or "not_home" here.
    on_foot = _clean_str(_get(device, "travel_mode")) == "pedestrian"
    if _clean_str(_get(device, "state")) != "PARKED" and not on_foot:
        return "not_home"
    return _place_state_name(_get(device, "last_place_name"))


def _current_road_state(device: Any) -> str:
    if _clean_str(_get(device, "state")) == "PARKED":
        value = _clean_str(_get(device, "last_place_name"))
    else:
        value = _clean_str(_get(device, "last_road_name"))
    return value or "unknown"


def _tracker_attributes(device: Any) -> dict[str, Any]:
    attributes: dict[str, Any] = {}

    lat = _as_float(_get(device, "last_snapped_lat"))
    lon = _as_float(_get(device, "last_snapped_lon"))
    if lat is None or lon is None:
        lat = _as_float(_get(device, "last_lat"))
        lon = _as_float(_get(device, "last_lon"))
    if lat is not None and lon is not None:
        attributes["latitude"] = round(lat, 6)
        attributes["longitude"] = round(lon, 6)

    battery = _as_float(_get(device, "battery_pct"))
    if battery is not None:
        attributes["battery_level"] = int(round(battery)) if 0 <= battery <= 100 else battery
    is_charging = _get(device, "is_charging")
    if isinstance(is_charging, bool):
        attributes["is_charging"] = is_charging

    for key, attribute in (
        ("last_speed_mph", "speed_mph"),
        ("last_bearing", "bearing"),
        ("speed_limit_mph", "speed_limit_mph"),
    ):
        value = _as_float(_get(device, key))
        if value is not None:
            attributes[attribute] = round(value, 2)

    road = _clean_str(_get(device, "last_road_name"))
    if road is not None:
        attributes["road"] = road
    place = _clean_str(_get(device, "last_place_name"))
    if place is not None:
        attributes["place"] = place
    avatar = _clean_str(_get(device, "avatar_url"))
    if avatar is not None:
        attributes["entity_picture"] = avatar
    state = _clean_str(_get(device, "state"))
    if state is not None:
        attributes["motion_state"] = state
    travel_mode = _clean_str(_get(device, "travel_mode"))
    if travel_mode is not None:
        attributes["travel_mode"] = travel_mode

    last_seen = _utc_seconds(_get(device, "last_seen_ts"))
    if last_seen is not None:
        attributes["last_seen"] = last_seen
    entered_at = _utc_seconds(_get(device, "place_entered_at"))
    if entered_at is not None:
        attributes["place_entered_at"] = entered_at
    active_trip_id = _as_int(_get(device, "active_trip_id"))
    if active_trip_id is not None:
        attributes["active_trip_id"] = active_trip_id
    return attributes


def _last_trip_state(last_trip: Any) -> str:
    distance_m = _as_float(_get(last_trip, "road_distance_m"))
    if distance_m is None:
        return "unknown"
    return f"{distance_m / _METRES_PER_MILE:.2f}"


def _last_trip_attributes(last_trip: Any) -> dict[str, Any]:
    attributes: dict[str, Any] = {}

    trip_id = _as_int(_get(last_trip, "id"))
    if trip_id is not None:
        attributes["trip_id"] = trip_id
    for key in ("status", "travel_mode"):
        value = _clean_str(_get(last_trip, key))
        if value is not None:
            attributes[key] = value
    for key in ("start_place", "end_place"):
        value = _clean_str(_get(last_trip, key))
        if value is not None:
            attributes[key] = value

    for key in ("started_at", "ended_at", "total_duration_s", "moving_duration_s", "stopped_duration_s"):
        value = _utc_seconds(_get(last_trip, key))
        if value is not None:
            attributes[key] = value
    for key in ("avg_moving_mph", "max_speed_mph", "match_confidence"):
        value = _as_float(_get(last_trip, key))
        if value is not None:
            attributes[key] = round(value, 3)
    for key in ("speeding_event_count", "harsh_brake_count", "rapid_accel_count"):
        value = _as_int(_get(last_trip, key))
        if value is not None:
            attributes[key] = value

    distance_m = _as_float(_get(last_trip, "road_distance_m"))
    if distance_m is not None:
        attributes["road_distance_m"] = round(distance_m, 1)
        attributes["road_distance_miles"] = round(distance_m / _METRES_PER_MILE, 3)

    route_summary = _decode_json(_get(last_trip, "road_summary_json"))
    if route_summary is not None:
        attributes["route_summary"] = route_summary
    return attributes


def _build_messages(
    device: Any,
    last_trip: Any | None,
    slug: str,
) -> tuple[list[tuple[str, bytes, bool]], list[str]]:
    """Build discovery + state messages for one device.

    Returns ``(messages, discovery_topics)``; discovery topics are only those
    that should be (re)published on this call.
    """

    prefix = _discovery_prefix()
    base = f"{_STATE_TOPIC_ROOT}/{slug}"
    device_info = _device_info(device, slug)
    origin = {"name": "Whereabouts"}
    tracker_object_id = f"whereabouts_{slug}"
    road_object_id = f"whereabouts_{slug}_current_road"
    trip_object_id = f"whereabouts_{slug}_last_trip"
    friendly_name = device_info["name"]

    configs: list[tuple[str, str, dict[str, Any]]] = [
        (
            "device_tracker",
            tracker_object_id,
            {
                "name": f"Whereabouts {friendly_name}",
                "object_id": tracker_object_id,
                "unique_id": f"{tracker_object_id}_tracker",
                "state_topic": f"{base}/state",
                "json_attributes_topic": f"{base}/attributes",
                "source_type": "gps",
                "icon": "mdi:account-move",
                "device": device_info,
                "origin": origin,
            },
        ),
        (
            "sensor",
            road_object_id,
            {
                "name": f"Whereabouts {friendly_name} current road",
                "object_id": road_object_id,
                "unique_id": road_object_id,
                "state_topic": f"{base}/current_road",
                "icon": "mdi:road-variant",
                "device": device_info,
                "origin": origin,
            },
        ),
        (
            "sensor",
            trip_object_id,
            {
                "name": f"Whereabouts {friendly_name} last trip",
                "object_id": trip_object_id,
                "unique_id": trip_object_id,
                "state_topic": f"{base}/last_trip",
                "json_attributes_topic": f"{base}/last_trip_attributes",
                "device_class": "distance",
                "unit_of_measurement": "mi",
                "suggested_display_precision": 2,
                "icon": "mdi:map-marker-distance",
                "device": device_info,
                "origin": origin,
            },
        ),
    ]

    messages: list[tuple[str, bytes, bool]] = []
    discovery_topics: list[str] = []
    now = time.monotonic()
    for component, object_id, config in configs:
        topic = f"{prefix}/{component}/{object_id}/config"
        last_sent = _discovery_sent.get(topic)
        if last_sent is None or now - last_sent >= _DISCOVERY_TTL_SECONDS:
            messages.append((topic, _json_payload(config), True))
            discovery_topics.append(topic)

    messages.append((f"{base}/state", _tracker_state(device).encode("utf-8"), True))
    messages.append((f"{base}/attributes", _json_payload(_tracker_attributes(device)), True))
    messages.append((f"{base}/current_road", _current_road_state(device).encode("utf-8"), True))
    if last_trip is not None:
        messages.append((f"{base}/last_trip", _last_trip_state(last_trip).encode("utf-8"), True))
        messages.append(
            (f"{base}/last_trip_attributes", _json_payload(_last_trip_attributes(last_trip)), True)
        )
    return messages, discovery_topics


# ---------------------------------------------------------------------------
# Public publisher
# ---------------------------------------------------------------------------


async def publish_device(device: Any, last_trip: Any | None = None) -> bool:
    """Publish MQTT Discovery entities and current state for one device.

    ``device`` may be an ORM object (``devices`` row) or a mapping with the p8
    column names; ``last_trip`` is an optional ``trips`` row/mapping and, when
    given, updates ``sensor.whereabouts_<person>_last_trip`` (state = road
    distance in miles, attributes = trip details with decoded JSON). Returns
    ``True`` when the broker accepted the publish and ``False`` when MQTT is
    not configured, not available or the session failed.
    """

    if device is None:
        raise TypeError("publish_device requires a device")
    if not _supervisor_token():
        log.debug("MQTT publish skipped: SUPERVISOR_TOKEN is not set")
        return False
    device_id = _as_int(_get(device, "id"))
    slug = _slugify(_get(device, "name"), f"device_{device_id if device_id is not None else 0}")

    broker = await _discover_broker()
    if broker is None:
        log.debug("MQTT publish for %s skipped: broker not discoverable", slug)
        return False

    messages, discovery_topics = _build_messages(device, last_trip, slug)
    async with _publish_lock():
        try:
            async with _mqtt_client(broker) as client:
                for topic, payload, retain in messages:
                    await client.publish(
                        topic,
                        payload=payload,
                        qos=1,
                        retain=retain,
                        timeout=_MQTT_TIMEOUT,
                    )
        except (aiomqtt.MqttError, OSError, TimeoutError) as exc:
            # Class name only: broker credentials must never reach the logs.
            log.warning("MQTT publish for %s failed (%s)", slug, type(exc).__name__)
            return False
        for topic in discovery_topics:
            _discovery_sent[topic] = time.monotonic()
    return True


def _reset_caches() -> None:
    """Clear broker/discovery caches (test helper; not part of the public API)."""

    global _broker_cache
    _broker_cache = None
    _discovery_sent.clear()
    _publish_locks.clear()
