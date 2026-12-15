"""Valhalla map matching for Whereabouts (plan pages 8-12).

Three public coroutines:

``live_match(points, options)``
    Stage 1, live road following. Matches the latest 12-20 fixes with
    ``/trace_attributes`` (``shape_match="map_snap"``) and returns the device
    update dict consumed by :mod:`backend.pipeline` (snapped position, bearing,
    road name, posted/inferred limit and a trailing ``[[lon, lat], ...]`` path).

``locate_road(lat, lon, options)``
    Name of the closest named road to one position via ``/locate``, or ``None``
    when there is none within ``ROAD_LOCATE_MAX_M``. For phones that are not
    producing a matchable trace (parked, dwelling, single fixes).

``match_trip(points, options)``
    Stage 2, full-trip finalisation. Selects a Valhalla costing from speed and
    activity, chunks long traces (1,200 points, 50-point overlap) and stitches
    the chunks on the overlapping directed ``edge.id`` run (``way_id`` repeats
    within one way and on out-and-back routes, so it cannot identify an edge).
    Returns::

        {
          "trip":   {road/analytics updates for the ``trips`` row},
          "edges":  [{trip_edges row dicts}],
          "events": [{driving_events row dicts}],
          "points": [input dicts in the same order, + speed_limit_mph],
        }

Contract notes:
  * Timestamps are UTC Unix seconds and every output list preserves the input
    order (the matcher sorts internally for Valhalla, never in the result).
  * ``options`` is a plain dict from ``config.yaml`` (attribute objects are also
    accepted). Recognised keys: ``valhalla_url``, ``valhalla_api_key``,
    ``valhalla_api_key_mode`` (``query_api_key``/``bearer``/``x_api_key``),
    ``units``, ``speed_tolerance_pct``, ``speed_tolerance_mph``,
    ``harsh_brake_mps2``, ``rapid_accel_mps2`` plus optional tuning keys
    ``live_points``,
    ``trail_limit``, ``gps_accuracy``, ``search_radius``,
    ``breakage_distance``, ``interpolation_distance``,
    ``turn_penalty_factor``, ``timeout_s``, ``travel_mode``/``costing``,
    ``chunk_points``, ``chunk_overlap``, ``single_chunk_points``,
    ``low_confidence``, ``start_place``, ``end_place`` and ``places``.
  * No database access and no silent failure: HTTP, decoding and validation
    errors raise.
  * ``edge.length`` already comes back trimmed to the traversed part of a
    partial first/last edge (Valhalla applies ``source_percent_along`` /
    ``target_percent_along`` itself), so road distance is the plain sum of the
    returned edge lengths. Trimming it again with ``distance_along_edge``, as
    the plan's prose formula suggests, undercounts severely: against Valhalla
    3.9.3 a 228 m same-edge trace reported 18 m.
  * Chunks are stitched on the directed ``edge.id``, which is stable across
    requests. ``edge.way_id`` is not unique: one OSM way becomes many directed
    edges and legitimately repeats on out-and-back routes, so stitching on it
    drops or double counts road. ``edge.id`` is requested in addition to the
    plan's attribute list.
  * Responses must be in kilometres (the request asks for ``kilometers``); any
    other unit raises instead of silently mixing miles and kilometres.
  * ``matched.type == "interpolated"`` is a successful snap along the route and
    counts as matched for confidence and lead-in/out detection; only
    ``"unmatched"`` becomes a dashed connector.
  * JSON columns are decoded Python objects: ``road_summary_json`` is a list of
    ``{road_name, length_m, percentage}`` and the lead-in/out connectors are
    GeoJSON ``LineString`` geometries.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx

EARTH_RADIUS_M = 6371008.8
MPS_TO_MPH = 2.2369362920544
KMH_TO_MPH = 0.621371
KM_TO_M = 1000.0
METRES_PER_MILE = 1609.344
UK_LIMITS_MPH = (20, 30, 40, 50, 60, 70)

DEFAULT_VALHALLA_URL = "http://local-valhalla-gb:8002"

# A single fix is only ever "on/near" a road this close to it.
ROAD_LOCATE_MAX_M = 60  # int: Valhalla parses "radius" as an unsigned integer
ROAD_LOCATE_TIMEOUT_S = 5.0
# Valhalla error code for "No suitable edges near location": an answer, not a fault.
_NO_EDGES_ERROR = 171
# A live match may name the latest fix from an earlier named match only this far away.
LIVE_ROAD_NAME_MAX_M = 100.0

TRACE_FILTER_ATTRIBUTES = [
    "edge.names",
    "edge.length",
    "edge.speed_limit",
    "edge.speed",
    "edge.road_class",
    "edge.way_id",
    "edge.id",
    "edge.begin_shape_index",
    "edge.end_shape_index",
    "matched.point",
    "matched.edge_index",
    "matched.distance_along_edge",
    "matched.type",
    "shape",
]


# ---------------------------------------------------------------------------
# Options and input validation
# ---------------------------------------------------------------------------
def _opt(options: Any, key: str, default: Any = None) -> Any:
    """Read an option from a dict-like or attribute-style options object."""
    if options is None:
        return default
    if isinstance(options, Mapping):
        value = options.get(key, default)
    else:
        value = getattr(options, key, default)
    return default if value is None else value


def _as_float(value: Any, key: str, default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"option {key!r} must be numeric") from exc


def _as_int(value: Any, key: str, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"option {key!r} must be an integer") from exc


def _prepare_points(points: Any) -> list[dict[str, Any]]:
    """Validate points and return them sorted chronologically.

    Each returned point carries ``_index``, its position in the caller's input
    list, so results can be mapped back to the original order. Duplicate or
    out-of-order timestamps are sorted; because Valhalla with ``use_timestamps``
    requires strictly increasing times, a duplicate stamp is nudged forward by
    one second in the request only (``_req_ts``) while ``ts_utc`` keeps the
    caller's value.
    """
    if not isinstance(points, (list, tuple)):
        raise TypeError("points must be a list of dicts")
    if not points:
        raise ValueError("points must not be empty")

    validated: list[dict[str, Any]] = []
    for index, raw in enumerate(points):
        if not isinstance(raw, dict):
            raise ValueError(f"point {index} is not a dict")
        try:
            lat = float(raw["lat"])
            lon = float(raw["lon"])
            ts = int(raw["ts_utc"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"point {index} needs numeric lat, lon and ts_utc") from exc
        if not (math.isfinite(lat) and math.isfinite(lon)):
            raise ValueError(f"point {index} has non-finite coordinates")
        if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
            raise ValueError(f"point {index} coordinates out of range")
        validated.append(
            {
                "_index": index,
                "ts_utc": ts,
                "lat": lat,
                "lon": lon,
                "accuracy_m": _optional_float(raw.get("accuracy_m")),
                "speed_mps": _optional_float(raw.get("speed_mps")),
                "bearing_deg": _optional_float(raw.get("bearing_deg")),
                "activity": _clean_str(raw.get("activity")),
            }
        )

    order = sorted(range(len(validated)), key=lambda i: (validated[i]["ts_utc"], i))
    prepared: list[dict[str, Any]] = []
    last_ts: int | None = None
    for position in order:
        point = validated[position]
        # Valhalla with use_timestamps requires strictly increasing times. Duplicate
        # stamps are nudged by one second for the request only; the caller's
        # original timestamp is preserved in ``ts_utc``.
        req_ts = point["ts_utc"] if last_ts is None else max(point["ts_utc"], last_ts + 1)
        point["_req_ts"] = req_ts
        last_ts = req_ts
        prepared.append(point)
    if not prepared:
        raise ValueError("no usable points after time ordering")
    return prepared


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# Geometry helpers (stdlib only)
# ---------------------------------------------------------------------------
def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _decode_polyline6(encoded: str, precision: int = 6) -> list[list[float]]:
    """Decode a Valhalla Polyline6 string into ``[lat, lon]`` pairs."""
    if not encoded:
        return []
    factor = float(10 ** precision)
    coords: list[list[float]] = []
    index = 0
    lat = 0
    lon = 0
    length = len(encoded)
    while index < length:
        for axis in ("lat", "lon"):
            result = 0
            shift = 0
            while True:
                if index >= length:
                    raise ValueError("truncated Polyline6 string")
                byte = ord(encoded[index]) - 63
                if byte < 0:
                    raise ValueError("invalid Polyline6 character")
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if axis == "lat":
                lat += delta
            else:
                lon += delta
        coords.append([lat / factor, lon / factor])
    return coords


def _encode_polyline6(coords: list[list[float]], precision: int = 6) -> str:
    """Encode ``[lat, lon]`` pairs to a Polyline6 string."""
    factor = int(10 ** precision)
    output: list[str] = []
    prev_lat = 0
    prev_lon = 0

    def encode_value(value: int) -> str:
        value = ~(value << 1) if value < 0 else (value << 1)
        chunks: list[str] = []
        while value >= 0x20:
            chunks.append(chr((0x20 | (value & 0x1F)) + 63))
            value >>= 5
        chunks.append(chr(value + 63))
        return "".join(chunks)

    for lat, lon in coords:
        lat_i = int(round(float(lat) * factor))
        lon_i = int(round(float(lon) * factor))
        output.append(encode_value(lat_i - prev_lat))
        output.append(encode_value(lon_i - prev_lon))
        prev_lat, prev_lon = lat_i, lon_i
    return "".join(output)


# ---------------------------------------------------------------------------
# Valhalla transport
# ---------------------------------------------------------------------------
class MatchingError(RuntimeError):
    """Raised when Valhalla cannot be reached or returns an unusable response."""


_ROAD_CLASS_NAMES = (
    "motorway",
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "unclassified",
    "residential",
    "service_other",
)


def _base_url(options: Any) -> str:
    url = str(_opt(options, "valhalla_url", DEFAULT_VALHALLA_URL)).rstrip("/")
    if url.endswith("/trace_attributes"):
        return url
    return url + "/trace_attributes"


def _redact_url(url: str) -> str:
    """Strip query string, fragment and userinfo so no API key can leak into an error."""
    try:
        parts = urlsplit(url)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        safe = parts._replace(query="", fragment="", netloc=netloc)
        return urlunsplit(safe)
    except Exception:
        return "<unable to redact>"


def _auth_request(url: str, options: Any) -> tuple[str, dict[str, str]]:
    """Return ``(url, headers)`` with the Valhalla key applied per ``valhalla_api_key_mode``.

    ``valhalla_api_key_mode`` is one of ``"query_api_key"`` (the default),
    ``"bearer"`` (``Authorization: Bearer <key>``) or ``"x_api_key"``
    (``X-API-Key: <key>``). With no key configured the URL is returned untouched.
    """
    api_key = _clean_str(_opt(options, "valhalla_api_key"))
    mode = str(_opt(options, "valhalla_api_key_mode", "query_api_key") or "query_api_key").strip().lower()
    if not api_key:
        return url, {}
    if mode == "bearer":
        return url, {"Authorization": f"Bearer {api_key}"}
    if mode == "x_api_key":
        return url, {"X-API-Key": api_key}
    # Default: append or replace the ``api_key`` query parameter safely. Any
    # pre-existing api_key is dropped first so the parameter is never doubled.
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "api_key"
    ]
    query.append(("api_key", api_key))
    return urlunsplit(parts._replace(query=urlencode(query))), {}


_AUTH_HEADER_NAMES = {"authorization", "x-api-key", "api-key", "apikey"}


def _scrub_text(
    text: str, url: str, headers: Mapping[str, str] | None = None
) -> str:
    """Remove any trace of ``url``, its ``api_key`` value, or an auth header value.

    Used for server-supplied bodies, which (in principle) could echo the request
    URL or credentials back; an API key must never reach a ``MatchingError`` message.
    """
    if url:
        text = text.replace(url, _redact_url(url))
    for match in re.finditer(r"[?&]api_key=([^&\s]+)", url or ""):
        raw_val = match.group(1)
        text = text.replace(raw_val, "<redacted>")
        decoded_val = unquote(raw_val)
        if decoded_val and decoded_val != raw_val:
            text = text.replace(decoded_val, "<redacted>")
    for name, value in (headers or {}).items():
        if not value or str(name).lower() not in _AUTH_HEADER_NAMES:
            continue
        text = text.replace(str(value), "<redacted>")
        # ``Authorization: Bearer <key>``: scrub the bare key too.
        token = str(value).split(" ", 1)[-1]
        if token and token != str(value):
            text = text.replace(token, "<redacted>")
    return re.sub(r"(api_key=)[^&\s\"']+", r"\1<redacted>", text)


def _trace_options(options: Any) -> dict[str, Any]:
    return {
        "gps_accuracy": _as_float(_opt(options, "gps_accuracy"), "gps_accuracy", 10.0),
        "search_radius": _as_float(_opt(options, "search_radius"), "search_radius", 45.0),
        "breakage_distance": _as_float(
            _opt(options, "breakage_distance"), "breakage_distance", 2000.0
        ),
        "interpolation_distance": _as_float(
            _opt(options, "interpolation_distance"), "interpolation_distance", 10.0
        ),
        "turn_penalty_factor": _as_int(
            _opt(options, "turn_penalty_factor"), "turn_penalty_factor", 200
        ),
    }


def _build_payload(
    points: list[dict[str, Any]], costing: str, options: Any
) -> dict[str, Any]:
    return {
        "costing": costing,
        "shape_match": "map_snap",
        "use_timestamps": True,
        "units": "kilometers",
        "trace_options": _trace_options(options),
        "filters": {"action": "include", "attributes": list(TRACE_FILTER_ATTRIBUTES)},
        "shape": [
            {
                "lat": point["lat"],
                "lon": point["lon"],
                "time": point.get("_req_ts", point["ts_utc"]),
            }
            for point in points
        ],
    }


def _make_client(options: Any) -> tuple[httpx.AsyncClient, bool]:
    """Return ``(client, owned)``; an injected client is left open for the caller."""
    injected = _opt(options, "client")
    if injected is not None:
        return injected, False
    timeout = _as_float(_opt(options, "timeout_s"), "timeout_s", 30.0)
    transport = _opt(options, "http_transport")
    if transport is not None:
        return httpx.AsyncClient(transport=transport, timeout=timeout), True
    return httpx.AsyncClient(timeout=timeout), True


async def _post_trace(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    try:
        response = await client.post(
            url, json=payload, headers=dict(headers) if headers else None
        )
    except httpx.HTTPError as exc:
        # ``str(exc)`` from httpx can embed the full request URL (and therefore the
        # api_key query parameter), so only the type name is reported.
        raise MatchingError(
            f"Valhalla request failed for {_redact_url(url)}: {type(exc).__name__}"
        ) from exc
    if response.status_code != 200:
        body = _scrub_text(response.text[:500], url, headers)
        raise MatchingError(
            f"Valhalla {_redact_url(url)} returned HTTP {response.status_code}: {body}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise MatchingError(f"Valhalla {_redact_url(url)} response was not JSON") from exc
    if not isinstance(data, dict):
        raise MatchingError(
            f"Valhalla {_redact_url(url)} response was not a JSON object"
        )
    if data.get("error") or data.get("error_code"):
        detail = _scrub_text(
            str(data.get("error") or data.get("error_message") or ""), url, headers
        )
        raise MatchingError(
            f"Valhalla {_redact_url(url)} error {data.get('error_code')}: {detail}"
        )
    return data


async def _post_locate(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    headers: Mapping[str, str] | None = None,
) -> list[Any]:
    """POST ``/locate`` and return its edge candidates (empty when no road is near)."""
    try:
        response = await client.post(
            url,
            json=payload,
            timeout=ROAD_LOCATE_TIMEOUT_S,
            headers=dict(headers) if headers else None,
        )
    except httpx.HTTPError as exc:
        # See ``_post_trace``: never let httpx's URL-bearing text reach the caller.
        raise MatchingError(
            f"Valhalla locate failed for {_redact_url(url)}: {type(exc).__name__}"
        ) from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise MatchingError(
            f"Valhalla locate {_redact_url(url)} returned HTTP {response.status_code} without JSON"
        ) from exc
    if isinstance(data, Mapping) and data.get("error_code") == _NO_EDGES_ERROR:
        return []
    if response.status_code != 200:
        code = data.get("error_code") if isinstance(data, Mapping) else None
        raise MatchingError(
            f"Valhalla locate {_redact_url(url)} returned HTTP {response.status_code} (error code {code})"
        )
    if not isinstance(data, list) or not data or not isinstance(data[0], Mapping):
        raise MatchingError(
            f"Valhalla locate {_redact_url(url)} response was not a location list"
        )
    edges = data[0].get("edges")
    if edges is None:
        return []
    if not isinstance(edges, list):
        raise MatchingError(
            f"Valhalla locate {_redact_url(url)} edges was not a list"
        )
    return edges


# ---------------------------------------------------------------------------
# Decoding helpers
# ---------------------------------------------------------------------------
def _edge_names(edge: Mapping[str, Any]) -> str | None:
    names = edge.get("names")
    if isinstance(names, (list, tuple)):
        for name in names:
            cleaned = _clean_str(name)
            if cleaned:
                return cleaned
    for key in ("name", "road_name"):
        cleaned = _clean_str(edge.get(key))
        if cleaned:
            return cleaned
    return None


def _road_class(edge: Mapping[str, Any]) -> str | None:
    value = edge.get("road_class")
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if 0 <= value < len(_ROAD_CLASS_NAMES):
            return _ROAD_CLASS_NAMES[value]
        return None
    cleaned = _clean_str(value)
    if cleaned is None:
        return None
    if cleaned.isdigit():
        index = int(cleaned)
        if 0 <= index < len(_ROAD_CLASS_NAMES):
            return _ROAD_CLASS_NAMES[index]
    return cleaned


def _parse_speed_kmh(value: Any) -> float | None:
    """Parse a Valhalla speed value into km/h (numbers are already km/h)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    text = str(value).strip().lower()
    if not text or text in {"none", "walk", "signals", "variable", "unlimited"}:
        return None
    token = text.replace("km/h", "").replace("kmh", "").replace("mph", "").strip()
    try:
        number = float(token)
    except ValueError:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    if "mph" in text:
        return number / KMH_TO_MPH
    return number


def _limit_mph(value_kmh: float | None, units: str = "imperial") -> float | int | None:
    """Convert a Valhalla km/h speed limit into the caller's display unit.

    ``metric`` keeps the limit in km/h, rounded to three decimals so that
    ``round(value * 1.609344)`` recovers the original integer km/h exactly.

    ``imperial`` snaps to the nearest 5 mph band, which is the posted-limit
    granularity worldwide: it maps both the UK series (35 -> 20, 48 -> 30,
    64 -> 40, 80 -> 50, 97 -> 60, 113 -> 70 km/h) and the US series
    (40 -> 25, 56 -> 35, 72 -> 45, 89 -> 55, 105 -> 65, 121 -> 75 km/h).
    """
    if value_kmh is None:
        return None
    if str(units).strip().lower() == "metric":
        return round(value_kmh / 1.609344, 3)
    mph = value_kmh * KMH_TO_MPH
    return max(5, int(round(mph / 5.0) * 5))


def _uk_limit_mph(value_kmh: float | None) -> int | None:
    """Legacy: round a km/h limit to the nearest UK 5-mph band (20-70)."""
    if value_kmh is None:
        return None
    mph = value_kmh * KMH_TO_MPH
    return min(UK_LIMITS_MPH, key=lambda limit: (abs(limit - mph), limit))


def _edge_limits(
    edge: Mapping[str, Any], units: str = "imperial"
) -> tuple[float | int | None, str | None]:
    posted = _parse_speed_kmh(edge.get("speed_limit"))
    if posted is not None:
        limit = _limit_mph(posted, units)
        if limit is not None:
            return limit, "posted"
    inferred = _parse_speed_kmh(edge.get("speed"))
    if inferred is not None:
        limit = _limit_mph(inferred, units)
        if limit is not None:
            return limit, "inferred"
    return None, None


def _edge_length_m(edge: Mapping[str, Any]) -> float:
    value = _optional_float(edge.get("length"))
    if value is None or value < 0:
        return 0.0
    return value * KM_TO_M


_KILOMETRE_UNITS = {"kilometers", "kilometer", "kilometres", "kilometre", "km"}


def _check_units(payload: Mapping[str, Any]) -> None:
    """Reject a response that is not in kilometres (the request's ``units``)."""
    units = payload.get("units")
    if units is None:
        # Stubs and older proxies omit the echo; the request asked for kilometres.
        return
    text = str(units).strip().lower()
    if text and text not in _KILOMETRE_UNITS:
        raise MatchingError(
            f"Valhalla returned units {units!r}; the request asked for kilometers"
        )


def _edge_span(edge: Mapping[str, Any]) -> tuple[float, float]:
    """Traversed fraction span of a (possibly partial) edge: ``(source, target)``.

    Valhalla only emits ``source_percent_along``/``target_percent_along`` when
    the edge is trimmed, so a missing value means that end is the edge's own
    start (0.0) or end (1.0).
    """
    source = _optional_float(edge.get("source_percent_along"))
    target = _optional_float(edge.get("target_percent_along"))
    source = 0.0 if source is None else max(0.0, min(1.0, source))
    target = 1.0 if target is None else max(0.0, min(1.0, target))
    if target < source:
        source, target = target, source
    return source, target


def _shape_indices(edge: Mapping[str, Any]) -> tuple[int | None, int | None]:
    begin = edge.get("begin_shape_index")
    end = edge.get("end_shape_index")
    begin_i = None if begin is None else _safe_int(begin)
    end_i = None if end is None else _safe_int(end)
    return begin_i, end_i


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decode_shape(payload: Mapping[str, Any]) -> list[list[float]]:
    encoded = payload.get("shape")
    if isinstance(encoded, str) and encoded:
        return _decode_polyline6(encoded, precision=6)
    if isinstance(encoded, list):
        coords: list[list[float]] = []
        for item in encoded:
            if isinstance(item, Mapping):
                lat = _optional_float(item.get("lat"))
                lon = _optional_float(item.get("lon"))
                if lat is not None and lon is not None:
                    coords.append([lat, lon])
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                lat = _optional_float(item[0])
                lon = _optional_float(item[1])
                if lat is not None and lon is not None:
                    coords.append([lat, lon])
        return coords
    return []


# Valhalla's meili::MatchResult::Type enum: kUnmatched=0, kInterpolated=1,
# kMatched=2 (valhalla/meili/match_result.h). Responses carry the string names,
# but pbf-style numeric stubs must map to the same order.
_MATCH_TYPES = {0: "unmatched", 1: "interpolated", 2: "matched"}


def _match_type(value: Any, has_point: bool) -> str:
    if isinstance(value, bool):
        return "matched" if has_point else "unmatched"
    if isinstance(value, int):
        return _MATCH_TYPES.get(value, "matched" if has_point else "unmatched")
    text = _clean_str(value)
    if text is not None:
        lowered = text.lower()
        if lowered in {"matched", "unmatched", "interpolated"}:
            return lowered
        if lowered.isdigit():
            return _MATCH_TYPES.get(int(lowered), "matched" if has_point else "unmatched")
    return "matched" if has_point else "unmatched"


def _matched_entries(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("matched_points")
    if raw is None:
        raw = payload.get("matched")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise MatchingError("Valhalla matched_points was not a list")
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            entries.append({"type": "unmatched", "point": None})
            continue
        point = item.get("point")
        point_dict: dict[str, float] | None = None
        if isinstance(point, Mapping):
            lat = _optional_float(point.get("lat"))
            lon = _optional_float(point.get("lon"))
            if lat is not None and lon is not None:
                point_dict = {"lat": lat, "lon": lon}
        if point_dict is None:
            # Valhalla's matched_points entries carry lat/lon at top level; the
            # plan's filter names (matched.point) suggest a nested object, so
            # both shapes are accepted.
            lat = _optional_float(item.get("lat"))
            lon = _optional_float(item.get("lon"))
            if lat is not None and lon is not None:
                point_dict = {"lat": lat, "lon": lon}
        edge_index = _safe_int(item.get("edge_index"))
        if edge_index is not None and edge_index < 0:
            edge_index = None
        entries.append(
            {
                "type": _match_type(item.get("type"), point_dict is not None),
                "point": point_dict,
                "edge_index": edge_index,
                "distance_along_edge": _optional_float(item.get("distance_along_edge")),
            }
        )
    return entries


def _nearest_vertex(shape: list[list[float]], lat: float, lon: float) -> int | None:
    if not shape:
        return None
    best_index = 0
    best_distance = math.inf
    for index, (s_lat, s_lon) in enumerate(shape):
        distance = _haversine_m(lat, lon, s_lat, s_lon)
        if distance < best_distance:
            best_distance = distance
            best_index = index
    return best_index


def _edge_for_vertex(edges: list[dict[str, Any]], vertex: int | None) -> int | None:
    if vertex is None:
        return None
    for index, edge in enumerate(edges):
        begin = edge.get("begin_shape_idx")
        end = edge.get("end_shape_idx")
        if begin is None or end is None:
            continue
        if begin <= vertex <= end:
            return index
    return None


def _edge_direction(edge: Mapping[str, Any]) -> float | None:
    geometry = edge.get("geometry") or []
    if len(geometry) >= 2:
        first = geometry[0]
        last = geometry[-1]
        if first != last:
            return _bearing_deg(first[0], first[1], last[0], last[1])
    return None


def _geometry_slice(
    shape: list[list[float]], begin: int | None, end: int | None
) -> list[list[float]]:
    if not shape:
        return []
    start = 0 if begin is None else max(0, min(begin, len(shape) - 1))
    stop = len(shape) - 1 if end is None else max(0, min(end, len(shape) - 1))
    if stop < start:
        start, stop = stop, start
    return [list(coord) for coord in shape[start : stop + 1]]


def _decode_edges(payload: Mapping[str, Any], shape: list[list[float]], units: str = "imperial") -> list[dict[str, Any]]:
    _check_units(payload)
    raw = payload.get("edges")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise MatchingError("Valhalla edges was not a list")
    edges: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise MatchingError(f"Valhalla edge {index} was not an object")
        begin_idx, end_idx = _shape_indices(item)
        limit_mph, limit_source = _edge_limits(item, units=units)
        way_id = item.get("way_id")
        edge_id = item.get("id")
        length_m = _edge_length_m(item)
        source, target = _edge_span(item)
        span = target - source
        # ``length`` is the trimmed length, so the full directed edge length is
        # recovered from the traversed span; only used when chunk overlaps are
        # unioned back together.
        full_length_m = length_m / span if span > 1e-9 else length_m
        edges.append(
            {
                "edge_id": None if edge_id is None else str(edge_id),
                "way_id": None if way_id is None else str(way_id),
                "road_name": _edge_names(item),
                "road_class": _road_class(item),
                "length_m": length_m,
                "full_length_m": full_length_m,
                "source_percent": source,
                "target_percent": target,
                "speed_limit_mph": limit_mph,
                "speed_limit_source": limit_source,
                "begin_shape_idx": begin_idx,
                "end_shape_idx": end_idx,
                "geometry": _geometry_slice(shape, begin_idx, end_idx),
            }
        )
    return edges


# ---------------------------------------------------------------------------
# Match alignment (request points <-> matched points <-> edges)
# ---------------------------------------------------------------------------
def _point_match(
    point: Mapping[str, Any],
    entry: Mapping[str, Any] | None,
    edges: list[dict[str, Any]],
    shape: list[list[float]],
) -> dict[str, Any]:
    """Bind one request point to its snapped coordinate, edge and limit."""
    snapped: dict[str, float] | None = None
    kind = "unmatched"
    edge_index: int | None = None
    fraction: float | None = None
    distance_along: float | None = None

    if entry is not None:
        kind = str(entry.get("type") or "unmatched")
        snapped = entry.get("point")
        if snapped is None and kind == "matched":
            kind = "unmatched"
        edge_index = entry.get("edge_index")
        distance_along = entry.get("distance_along_edge")

    vertex: int | None = None
    if snapped is None and shape and (entry is None or kind == "matched"):
        # No usable snapped coordinate (short/truncated response or a matched
        # entry without a point): snap to the nearest shape vertex instead.
        vertex = _nearest_vertex(shape, point["lat"], point["lon"])
        if vertex is not None:
            snapped = {"lat": shape[vertex][0], "lon": shape[vertex][1]}
            kind = "interpolated"
    if edge_index is None and kind != "unmatched":
        edge_index = _edge_for_vertex(edges, vertex)

    edge: dict[str, Any] | None = None
    if edge_index is not None and 0 <= edge_index < len(edges):
        edge = edges[edge_index]
        # ``distance_along_edge`` is a fraction of the *full* directed edge, not
        # of its trimmed length, so it is usable as-is.
        if distance_along is not None:
            fraction = max(0.0, min(1.0, float(distance_along)))
    if fraction is None and edge is not None and vertex is not None:
        begin = edge.get("begin_shape_idx")
        end = edge.get("end_shape_idx")
        if begin is not None and end is not None and end > begin:
            fraction = max(0.0, min(1.0, (vertex - begin) / float(end - begin)))

    limit = edge.get("speed_limit_mph") if edge else None
    source = edge.get("speed_limit_source") if edge else None
    return {
        "index": point["_index"],
        "ts_utc": point["ts_utc"],
        "type": kind,
        "snapped": snapped,
        "edge_index": edge_index,
        "fraction": fraction,
        "road_name": edge.get("road_name") if edge else None,
        "road_class": edge.get("road_class") if edge else None,
        "speed_limit_mph": limit,
        "speed_limit_source": source,
    }


def _align_matches(
    points: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    shape: list[list[float]],
) -> list[dict[str, Any]]:
    """Align matched_points to request points, tolerating a short/absent list.

    Valhalla returns one matched point per input shape point for a successful
    trace, but truncated or edited responses are handled by matching each input
    point to its nearest shape vertex instead of mis-indexing the entries.
    """
    aligned = len(entries) == len(points)
    matches: list[dict[str, Any]] = []
    for position, point in enumerate(points):
        entry = entries[position] if aligned and position < len(entries) else None
        matches.append(_point_match(point, entry, edges, shape))
    return matches


def _edge_key(edge: Mapping[str, Any]) -> tuple[str, ...]:
    """Identity used to stitch chunks: the directed edge id when available."""
    edge_id = edge.get("edge_id")
    if edge_id is not None:
        return ("id", str(edge_id))
    way_id = edge.get("way_id")
    if way_id is not None:
        return ("way", str(way_id))
    name = _clean_str(edge.get("road_name"))
    if name:
        return ("name", name)
    return ("missing",)


def _spans_compatible(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """True when two views of a directed edge overlap or touch (same traversal)."""
    eps = 1e-3
    return not (
        first["target_percent"] + eps < second["source_percent"]
        or second["target_percent"] + eps < first["source_percent"]
    )


def _merge_edge_pair(acc: dict[str, Any], new: Mapping[str, Any]) -> None:
    """Union two views of the same directed edge seen from adjacent chunks."""
    source = min(acc["source_percent"], new["source_percent"])
    target = max(acc["target_percent"], new["target_percent"])
    full = max(acc.get("full_length_m") or 0.0, new.get("full_length_m") or 0.0)
    acc_span = acc["target_percent"] - acc["source_percent"]
    new_span = new["target_percent"] - new["source_percent"]
    acc["source_percent"], acc["target_percent"] = source, target
    if full > 0:
        acc["full_length_m"] = full
        acc["length_m"] = full * max(0.0, target - source)
    if new_span > acc_span and new.get("geometry"):
        acc["geometry"] = new["geometry"]


def _merge_edges(
    acc: list[dict[str, Any]], new: list[dict[str, Any]], overlap_hint: int
) -> list[dict[str, Any]]:
    """Stitch edge sequences on their overlapping directed-edge run (plan p10).

    Adjacent chunks are matched independently, so the ``overlap`` shared fixes
    can resolve to the same directed edges with different trim spans. The
    longest suffix/prefix run of ``edge.id`` is merged into one row whose span
    is the union of both views, which keeps a partially shared edge from being
    counted twice or dropped. If the response carries no ``edge.id`` (synthetic
    stub), fall back to the plan's ``way_id`` match, which cannot tell repeated
    traversals of one way apart.
    """
    if not acc:
        return list(new)
    if not new:
        return acc
    acc_keys = [_edge_key(edge) for edge in acc]
    new_keys = [_edge_key(edge) for edge in new]
    max_k = min(len(acc_keys), len(new_keys), max(4, int(overlap_hint)))
    for k in range(max_k, 0, -1):
        prefix = new_keys[:k]
        if acc_keys[-k:] != prefix or all(key[0] == "missing" for key in prefix):
            continue
        base = len(acc) - k
        if prefix[0][0] == "id":
            # Disjoint spans mean the same directed edge was revisited (e.g. a
            # loop), not one shared traversal, so leave both traversals intact.
            if any(
                not _spans_compatible(acc[base + offset], new[offset])
                for offset in range(k)
            ):
                continue
            for offset in range(k):
                _merge_edge_pair(acc[base + offset], new[offset])
        return acc + new[k:]
    return acc + new


# ---------------------------------------------------------------------------
# Trip analytics (plan p11)
# ---------------------------------------------------------------------------
def _raw_distance_m(points: list[dict[str, Any]]) -> float:
    total = 0.0
    for prev, cur in zip(points, points[1:]):
        total += _haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
    return total


def _road_distance_m(edges: list[dict[str, Any]]) -> float:
    """Road-accurate distance from matched edges (plan p11 item 1).

    Valhalla has already trimmed the partial first and last edge (see
    ``source_percent_along``/``target_percent_along``), so the traversed
    distance is simply the sum of the returned edge lengths. Re-applying the
    plan's ``length * distance_along_edge`` trim would count the partial edge
    removal twice: against Valhalla 3.9.3 a 228 m same-edge trace reported 18 m.
    """
    return max(0.0, sum(max(0.0, edge["length_m"]) for edge in edges))


def _duration_metrics(points: list[dict[str, Any]]) -> tuple[int, int, int, float]:
    total = max(0, int(points[-1]["ts_utc"]) - int(points[0]["ts_utc"]))
    stopped = 0.0
    for prev, cur in zip(points, points[1:]):
        dt = int(cur["ts_utc"]) - int(prev["ts_utc"])
        if dt <= 0:
            continue
        speed = cur.get("speed_mps")
        if speed is not None and speed < 0.45:
            stopped += dt
    stopped_s = int(round(min(float(total), stopped)))
    moving_s = max(0, total - stopped_s)
    return total, moving_s, stopped_s, moving_s / 3600.0


def _max_speed_mps(points: list[dict[str, Any]]) -> float:
    speeds = [p["speed_mps"] for p in points if p.get("speed_mps") is not None]
    if speeds:
        return max(speeds)
    best = 0.0
    for prev, cur in zip(points, points[1:]):
        dt = int(cur["ts_utc"]) - int(prev["ts_utc"])
        if 0 < dt <= 30:
            best = max(best, _haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"]) / dt)
    return best


def _severity(excess_ratio: float) -> str:
    if excess_ratio >= 1.2:
        return "high"
    if excess_ratio >= 1.05:
        return "medium"
    return "low"


def _speeding_events(
    points: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    tol_pct: float,
    tol_mph: float,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []

    def flush() -> None:
        if len(run) < 2:
            run.clear()
            return
        span = int(run[-1]["ts_utc"]) - int(run[0]["ts_utc"])
        if span < 5:
            run.clear()
            return
        peak = max(run, key=lambda sample: sample["observed_mph"])
        events.append(
            {
                "ts_utc": int(peak["ts_utc"]),
                "event_type": "speeding",
                "lat": peak["lat"],
                "lon": peak["lon"],
                "road_name": peak["road_name"],
                "observed_mph": round(peak["observed_mph"], 1),
                "limit_mph": peak["limit_mph"],
                "accel_mps2": None,
                "duration_s": span,
                "severity": _severity(peak["observed_mph"] / peak["limit_mph"]),
            }
        )
        run.clear()

    for point, match in zip(points, matches):
        speed = point.get("speed_mps")
        limit = match.get("speed_limit_mph")
        if speed is None or limit is None:
            flush()
            continue
        observed = speed * MPS_TO_MPH
        if observed > limit * (1.0 + tol_pct / 100.0) + tol_mph:
            snapped = match.get("snapped") or {"lat": point["lat"], "lon": point["lon"]}
            entry = {
                "ts_utc": int(point["ts_utc"]),
                "lat": snapped["lat"],
                "lon": snapped["lon"],
                "observed_mph": observed,
                "limit_mph": limit,
                "road_name": match.get("road_name"),
                "edge_index": match.get("edge_index"),
            }
            # One event per continuous excess run on the same road/limit.
            if run and (
                run[-1]["limit_mph"] != limit
                or run[-1]["edge_index"] != entry["edge_index"]
            ):
                flush()
            run.append(entry)
        else:
            flush()
    flush()
    return events


def _accel_samples(
    points: list[dict[str, Any]], matches: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for position in range(1, len(points)):
        prev, cur = points[position - 1], points[position]
        dt = int(cur["ts_utc"]) - int(prev["ts_utc"])
        if not 1 <= dt <= 5:
            continue
        v1, v2 = prev.get("speed_mps"), cur.get("speed_mps")
        if v1 is None or v2 is None:
            continue
        for candidate in (prev, cur):
            accuracy = candidate.get("accuracy_m")
            if accuracy is not None and accuracy > 25.0:
                break
        else:
            match = matches[position]
            snapped = match.get("snapped") or {"lat": cur["lat"], "lon": cur["lon"]}
            samples.append(
                {
                    "ts_utc": int(cur["ts_utc"]),
                    "lat": snapped["lat"],
                    "lon": snapped["lon"],
                    "accel": (v2 - v1) / dt,
                    "road_name": match.get("road_name"),
                }
            )
    return samples


def _smooth_accel(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    smoothed: list[dict[str, Any]] = []
    window: list[float] = []
    for sample in samples:
        window.append(sample["accel"])
        if len(window) > 3:
            window.pop(0)
        smoothed.append({**sample, "accel": sum(window) / len(window)})
    return smoothed


def _accel_events(
    samples: list[dict[str, Any]], harsh_mps2: float, rapid_mps2: float
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal active
        if active is not None:
            peak = active["peak"]
            magnitude = abs(peak["accel"])
            threshold = abs(harsh_mps2 if active["type"] == "harsh_brake" else rapid_mps2)
            events.append(
                {
                    "ts_utc": int(active["start_ts"]),
                    "event_type": active["type"],
                    "lat": peak["lat"],
                    "lon": peak["lon"],
                    "road_name": peak.get("road_name"),
                    "observed_mph": None,
                    "limit_mph": None,
                    "accel_mps2": round(peak["accel"], 2),
                    "duration_s": max(1, int(active["end_ts"]) - int(active["start_ts"])),
                    "severity": "high" if magnitude >= threshold * 1.5 else "medium",
                }
            )
            active = None

    for sample in samples:
        accel = sample["accel"]
        if accel <= harsh_mps2:
            kind = "harsh_brake"
            peak_key = "low"
        elif accel >= rapid_mps2:
            kind = "rapid_accel"
            peak_key = "high"
        else:
            flush()
            continue
        if (
            active is not None
            and active["type"] == kind
            and sample["ts_utc"] - active["end_ts"] <= 5
        ):
            active["end_ts"] = sample["ts_utc"]
            peak = active["peak"]
            if (peak_key == "low" and accel < peak["accel"]) or (
                peak_key == "high" and accel > peak["accel"]
            ):
                active["peak"] = sample
        else:
            flush()
            active = {
                "type": kind,
                "start_ts": sample["ts_utc"],
                "end_ts": sample["ts_utc"],
                "peak": sample,
            }
    flush()
    return events


def _road_summary(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group edges by road name into ``{road_name, length_m, percentage}`` rows.

    Unnamed edges are skipped rather than bucketed, so "6.4 mi via A96 (71%) and
    Mayne Road (14%)" (plan p11) is not diluted by service-road stubs whose
    percentage then fails to add to 100.
    """
    totals: dict[str, float] = {}
    for edge in edges:
        name = _clean_str(edge.get("road_name"))
        if not name:
            continue
        totals[name] = totals.get(name, 0.0) + max(0.0, edge["length_m"])
    total = sum(totals.values())
    if total <= 0:
        return []
    rows = [
        {
            "road_name": name,
            "length_m": round(length, 1),
            "percentage": round(length / total * 100.0, 1),
        }
        for name, length in totals.items()
    ]
    rows.sort(key=lambda row: (-row["length_m"], row["road_name"]))
    return rows


def _apply_observed_speeds(
    edges: list[dict[str, Any]], points: list[dict[str, Any]], matches: list[dict[str, Any]]
) -> None:
    observed: dict[int, list[float]] = {}
    for point, match in zip(points, matches):
        edge_index = match.get("edge_index")
        speed = point.get("speed_mps")
        if edge_index is None or speed is None:
            continue
        observed.setdefault(edge_index, []).append(speed * MPS_TO_MPH)
    for index, values in observed.items():
        if 0 <= index < len(edges):
            edges[index]["avg_observed_mph"] = round(sum(values) / len(values), 1)
            edges[index]["max_observed_mph"] = round(max(values), 1)


def _edge_output(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for seq, edge in enumerate(edges):
        output.append(
            {
                "seq": seq,
                "way_id": edge.get("way_id"),
                "road_name": edge.get("road_name"),
                "road_class": edge.get("road_class"),
                "length_m": round(edge["length_m"], 1),
                "speed_limit_mph": edge.get("speed_limit_mph"),
                "speed_limit_source": edge.get("speed_limit_source"),
                "avg_observed_mph": edge.get("avg_observed_mph"),
                "max_observed_mph": edge.get("max_observed_mph"),
                "begin_shape_idx": edge.get("begin_shape_idx"),
                "end_shape_idx": edge.get("end_shape_idx"),
            }
        )
    return output


def _geojson_line(coords: list[list[float]]) -> dict[str, Any] | None:
    if len(coords) < 2:
        return None
    return {"type": "LineString", "coordinates": coords}


def _lead_geojson(
    raw: list[list[float]], snapped: list[float], before: bool
) -> dict[str, Any] | None:
    """LineString joining raw unmatched coordinates to a matched snap.

    ``before`` draws ``raw -> snap`` (lead-in); otherwise ``snap -> raw`` (lead-out).
    Coordinates are ``[lon, lat]`` GeoJSON order.
    """
    anchor = [round(snapped[1], 6), round(snapped[0], 6)]
    raws = [[round(lon, 6), round(lat, 6)] for lat, lon in raw]
    coords = raws + [anchor] if before else [anchor] + raws
    return _geojson_line(coords)


def _fallback_place(points: list[dict[str, Any]], matches: list[dict[str, Any]], first: bool) -> str | None:
    """First/last non-empty road name as ``Near <road>`` (plan p11 item 5)."""
    sequence = zip(points, matches) if first else zip(reversed(points), reversed(matches))
    for _, match in sequence:
        name = _clean_str(match.get("road_name"))
        if name:
            return f"Near {name}"
    return None


def _option_places(options: Any) -> list[tuple[str, float, float, float]]:
    """Parse an optional ``places`` option (HA zones) for origin/destination labels."""
    raw = _opt(options, "places")
    if not isinstance(raw, (list, tuple)):
        return []
    places: list[tuple[str, float, float, float]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = _clean_str(item.get("name"))
        lat = _optional_float(item.get("lat"))
        lon = _optional_float(item.get("lon"))
        if not name or lat is None or lon is None:
            continue
        radius = _optional_float(item.get("radius_m"))
        if radius is None:
            radius = _optional_float(item.get("radius"))
        places.append((name, lat, lon, abs(radius) if radius else 100.0))
    return places


def _place_name(
    coord: Any, places: list[tuple[str, float, float, float]]
) -> str | None:
    if coord is None:
        return None
    if isinstance(coord, Mapping):
        lat = _optional_float(coord.get("lat"))
        lon = _optional_float(coord.get("lon"))
    elif isinstance(coord, (list, tuple)) and len(coord) >= 2:
        lat = _optional_float(coord[0])
        lon = _optional_float(coord[1])
    else:
        return None
    if lat is None or lon is None:
        return None
    for name, place_lat, place_lon, radius in places:
        if _haversine_m(lat, lon, place_lat, place_lon) <= radius:
            return name
    return None


def _resolve_place(
    coords: list[Any],
    explicit: str | None,
    places: list[tuple[str, float, float, float]],
    fallback: str | None,
) -> str | None:
    """Place label: explicit > HA zone around the raw/snapped point > road fallback."""
    if explicit:
        return explicit
    for coord in coords:
        zone = _place_name(coord, places)
        if zone:
            return zone
    return fallback


def _travel_mode(points: list[dict[str, Any]], options: Any) -> str:
    requested = _clean_str(_opt(options, "travel_mode") or _opt(options, "costing"))
    if requested in {"auto", "bicycle", "pedestrian"}:
        return requested
    max_speed = _max_speed_mps(points)
    activities = [
        str(point["activity"]).lower()
        for point in points
        if point.get("activity")
    ]
    walking = sum(1 for item in activities if "walk" in item or "run" in item)
    cycling = sum(1 for item in activities if "cycl" in item or "bike" in item)
    median_walk = activities and walking >= len(activities) / 2.0
    median_cycle = activities and cycling >= len(activities) / 2.0
    if max_speed < 3.5 and median_walk:
        return "pedestrian"
    if max_speed < 10.0 and median_cycle:
        return "bicycle"
    return "auto"


# ---------------------------------------------------------------------------
# Chunking and stitching (plan p10 item 2)
# ---------------------------------------------------------------------------
def _chunk_ranges(count: int, chunk_points: int, overlap: int) -> list[tuple[int, int]]:
    if chunk_points <= overlap:
        raise ValueError("chunk_points must be greater than chunk_overlap")
    if count <= chunk_points:
        return [(0, count)]
    ranges: list[tuple[int, int]] = []
    start = 0
    step = chunk_points - overlap
    while start < count:
        end = min(count, start + chunk_points)
        ranges.append((start, end))
        if end >= count:
            break
        start += step
    return ranges


def _stitch_chunk(
    state: dict[str, Any],
    prepared: list[dict[str, Any]],
    start: int,
    end: int,
    payload: dict[str, Any],
    overlap: int,
    units: str,
) -> None:
    local_shape = _decode_shape(payload)
    local_edges = _decode_edges(payload, local_shape, units=units)
    entries = _matched_entries(payload)
    chunk_points = prepared[start:end]
    local_matches = _align_matches(chunk_points, entries, local_edges, local_shape)

    base_edge_index = len(state["edges"])
    merged_edges = _merge_edges(state["edges"], local_edges, overlap * 2)
    duplicate_prefix = base_edge_index + len(local_edges) - len(merged_edges)

    for position, match in enumerate(local_matches):
        edge_index = match.get("edge_index")
        if edge_index is not None:
            if edge_index < duplicate_prefix:
                match["edge_index"] = base_edge_index - duplicate_prefix + edge_index
            else:
                match["edge_index"] = base_edge_index + edge_index - duplicate_prefix
        global_point_index = start + position
        # First chunk wins for points shared via the overlap.
        state["matches"].setdefault(global_point_index, match)

    for local_index in range(duplicate_prefix, len(local_edges)):
        global_index = base_edge_index + local_index - duplicate_prefix
        merged_edges[global_index]["geometry"] = local_edges[local_index].get("geometry") or []

    state["edges"] = merged_edges


def _rebuild_shape_from_edges(
    edges: list[dict[str, Any]],
    prepared: list[dict[str, Any]],
    matches: list[dict[str, Any] | None],
) -> list[list[float]]:
    """Concatenate per-edge geometry into one de-duplicated shape and renumber edges."""
    shape: list[list[float]] = []
    for edge_index, edge in enumerate(edges):
        geometry = edge.get("geometry") or []
        if not geometry:
            geometry = [
                [match["snapped"]["lat"], match["snapped"]["lon"]]
                for match in matches
                if match and match.get("edge_index") == edge_index and match.get("snapped")
            ]
        if not geometry:
            edge["begin_shape_idx"] = None
            edge["end_shape_idx"] = None
            continue
        if shape and shape[-1] == geometry[0]:
            begin = len(shape) - 1
            shape.extend(geometry[1:])
        else:
            begin = len(shape)
            shape.extend([list(coord) for coord in geometry])
        edge["begin_shape_idx"] = begin
        edge["end_shape_idx"] = len(shape) - 1
    return shape


def _snapped_shape(
    prepared: list[dict[str, Any]],
    matches: list[dict[str, Any] | None],
) -> list[list[float]]:
    coords: list[list[float]] = []
    for point, match in zip(prepared, matches):
        if match and match.get("snapped"):
            coord = [match["snapped"]["lat"], match["snapped"]["lon"]]
        else:
            coord = [point["lat"], point["lon"]]
        if not coords or coords[-1] != coord:
            coords.append(coord)
    return coords


def _leading_unmatched(
    prepared: list[dict[str, Any]], matches: list[dict[str, Any] | None], first: bool
) -> tuple[list[list[float]], list[float] | None]:
    """Return raw coordinates before the first (or after the last) matched snap.

    The coordinates come back in chronological travel order in both cases.
    """
    indices = range(len(prepared)) if first else range(len(prepared) - 1, -1, -1)
    raw: list[list[float]] = []
    anchor: list[float] | None = None
    for index in indices:
        point = prepared[index]
        match = matches[index]
        matched = bool(
            match
            and match.get("snapped")
            and match.get("type") in {"matched", "interpolated"}
        )
        if matched:
            if raw:
                anchor = [match["snapped"]["lat"], match["snapped"]["lon"]]
            break
        raw.append([point["lat"], point["lon"]])
    if first:
        return raw, anchor
    return list(reversed(raw)), anchor


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
async def _match_prepared(
    prepared: list[dict[str, Any]], options: Any
) -> dict[str, Any]:
    """Run the full pipeline against Valhalla with chunking and stitching."""
    costing = _travel_mode(prepared, options)
    units = str(_opt(options, "units", "imperial") or "imperial").strip().lower()
    chunk_points = _as_int(_opt(options, "chunk_points"), "chunk_points", 1200)
    overlap = _as_int(_opt(options, "chunk_overlap"), "chunk_overlap", 50)
    single = _as_int(_opt(options, "single_chunk_points"), "single_chunk_points", 1500)
    if chunk_points <= 0 or overlap < 0:
        raise ValueError("chunk_points must be positive and chunk_overlap non-negative")
    if len(prepared) <= single:
        ranges = [(0, len(prepared))]
    else:
        ranges = _chunk_ranges(len(prepared), chunk_points, overlap)

    url = _base_url(options)
    url, auth_headers = _auth_request(url, options)
    client, owned = _make_client(options)
    state: dict[str, Any] = {"edges": [], "matches": {}}
    try:
        for start, end in ranges:
            chunk = prepared[start:end]
            payload = _build_payload(chunk, costing, options)
            response = await _post_trace(client, url, payload, headers=auth_headers)
            if response.get("shape") in (None, "") and not response.get("edges"):
                raise MatchingError("Valhalla returned no matched geometry")
            _stitch_chunk(state, prepared, start, end, response, overlap, units)
    finally:
        if owned:
            await client.aclose()

    matches: list[dict[str, Any] | None] = [None] * len(prepared)
    for index, match in state["matches"].items():
        matches[index] = match
    for index, match in enumerate(matches):
        if match is None:
            # Chunks must cover every point; anything missing is matched from its
            # own coordinate so the arrays stay aligned.
            matches[index] = _point_match(prepared[index], None, state["edges"], [])

    edges: list[dict[str, Any]] = state["edges"]
    shape = _rebuild_shape_from_edges(edges, prepared, matches)
    if not shape:
        shape = _snapped_shape(prepared, matches)
    return {
        "costing": costing,
        "edges": edges,
        "matches": matches,
        "shape": shape,
    }


async def live_match(points: list[dict[str, Any]], options: Any = None) -> dict[str, Any]:
    """Stage 1: match the latest fixes and return device update fields.

    Returns ``last_snapped_lat``, ``last_snapped_lon``, ``last_bearing``,
    ``last_road_name``, ``speed_limit_mph`` and ``trail`` (``[[lon, lat], ...]``).
    """
    prepared = _prepare_points(points)
    window = _as_int(_opt(options, "live_points"), "live_points", 20)
    if window < 1:
        raise ValueError("live_points must be at least 1")
    trail_limit = _as_int(_opt(options, "trail_limit"), "trail_limit", 250)
    live_points = prepared[-window:]
    if len(live_points) < 2:
        # Valhalla needs at least two shape points; report the raw fix instead of
        # failing the live stream on the very first fix of a trip.
        point = live_points[-1]
        return {
            "last_snapped_lat": round(point["lat"], 6),
            "last_snapped_lon": round(point["lon"], 6),
            "last_bearing": (
                None
                if point.get("bearing_deg") is None
                else round(float(point["bearing_deg"]), 1)
            ),
            "last_road_name": None,
            "speed_limit_mph": None,
            "trail": [[round(point["lon"], 6), round(point["lat"], 6)]],
        }
    result = await _match_prepared(live_points, options)

    matches = result["matches"]
    edges = result["edges"]
    last_point = live_points[-1]
    last_match = matches[-1] if matches else None

    snapped = None
    for match in reversed(matches):
        if match and match.get("snapped"):
            snapped = match["snapped"]
            last_match = match
            break
    if snapped is None:
        snapped = {"lat": last_point["lat"], "lon": last_point["lon"]}

    if len(live_points) >= 2:
        fallback_bearing = _bearing_deg(
            live_points[-2]["lat"],
            live_points[-2]["lon"],
            last_point["lat"],
            last_point["lon"],
        )
    else:
        fallback_bearing = None

    def _near_latest(match: Mapping[str, Any] | None) -> bool:
        """Whether a match is close enough to the latest fix to name its road."""
        if not match or match.get("type") == "unmatched" or not match.get("snapped"):
            return False
        return (
            _haversine_m(
                match["snapped"]["lat"],
                match["snapped"]["lon"],
                last_point["lat"],
                last_point["lon"],
            )
            <= LIVE_ROAD_NAME_MAX_M
        )

    bearing = fallback_bearing
    road_name = None
    limit_mph = None
    edge_index = last_match.get("edge_index") if last_match else None
    if edge_index is not None and 0 <= edge_index < len(edges):
        edge = edges[edge_index]
        road_name = edge.get("road_name") if _near_latest(last_match) else None
        limit_mph = edge.get("speed_limit_mph")
        direction = _edge_direction(edge)
        if direction is not None:
            bearing = direction
            if fallback_bearing is not None:
                delta = abs(direction - fallback_bearing) % 360.0
                if min(delta, 360.0 - delta) > 90.0:
                    bearing = (direction + 180.0) % 360.0
    if road_name is None:
        # Unnamed service edges (and the short 12-20 point window around a
        # junction) inherit the most recent named edge, but only a nearby one: after
        # unmatched fixes the last named edge can be streets behind the phone.
        for match in reversed(matches):
            if not _near_latest(match):
                continue
            candidate = _clean_str(match.get("road_name")) if match else None
            if candidate:
                road_name = candidate
                break
    if limit_mph is None:
        for match in reversed(matches):
            if match and match.get("speed_limit_mph") is not None:
                limit_mph = match["speed_limit_mph"]
                break

    trail: list[list[float]] = []
    for match in matches:
        if match and match.get("snapped"):
            coord = [round(match["snapped"]["lon"], 6), round(match["snapped"]["lat"], 6)]
            if not trail or trail[-1] != coord:
                trail.append(coord)
    if len(trail) < 2:
        trail = [
            [round(coord[1], 6), round(coord[0], 6)]
            for coord in result["shape"]
        ]
    if trail_limit > 0:
        trail = trail[-trail_limit:]

    return {
        "last_snapped_lat": round(float(snapped["lat"]), 6),
        "last_snapped_lon": round(float(snapped["lon"]), 6),
        "last_bearing": None if bearing is None else round(float(bearing), 1),
        "last_road_name": road_name,
        # Road limits are for drivers.
        "speed_limit_mph": (
            None if limit_mph is None or result["costing"] != "auto" else float(limit_mph)
        ),
        "trail": trail,
    }


async def locate_road(lat: float, lon: float, options: Any = None) -> str | None:
    """Name the closest named road within ``ROAD_LOCATE_MAX_M`` of one position.

    Unnamed edges (drives, car-park aisles) are skipped in favour of the nearest named
    road. ``None`` means Valhalla answered and nothing suitable is near; transport and
    response errors raise ``MatchingError``.
    """
    lat, lon = float(lat), float(lon)
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError("coordinates out of range")
    payload = {
        "locations": [
            {
                "lat": lat,
                "lon": lon,
                # ``radius`` returns every edge in range rather than only the closest;
                # ``search_cutoff`` stops the fallback to roads kilometres away.
                "radius": ROAD_LOCATE_MAX_M,
                "search_cutoff": ROAD_LOCATE_MAX_M,
            }
        ],
        "costing": "auto",
        "verbose": True,
    }
    url = _base_url(options).removesuffix("/trace_attributes") + "/locate"
    url, auth_headers = _auth_request(url, options)
    client, owned = _make_client(options)
    try:
        candidates = await _post_locate(client, url, payload, headers=auth_headers)
    finally:
        if owned:
            await client.aclose()

    best: tuple[float, str] | None = None
    for edge in candidates:
        if not isinstance(edge, Mapping):
            continue
        info = edge.get("edge_info")
        name = _edge_names(info) if isinstance(info, Mapping) else None
        distance = _optional_float(edge.get("distance"))
        if distance is None:
            road_lat = _optional_float(edge.get("correlated_lat"))
            road_lon = _optional_float(edge.get("correlated_lon"))
            if road_lat is not None and road_lon is not None:
                distance = _haversine_m(lat, lon, road_lat, road_lon)
        if name is None or distance is None or not 0.0 <= distance <= ROAD_LOCATE_MAX_M:
            continue
        if best is None or distance < best[0]:
            best = (distance, name)
    return best[1] if best else None


async def match_trip(points: list[dict[str, Any]], options: Any = None) -> dict[str, Any]:
    """Stage 2: full-trip matching plus road analytics (plan pp.10-11)."""
    prepared = _prepare_points(points)
    if len(prepared) < 2:
        raise ValueError("match_trip needs at least 2 points")
    result = await _match_prepared(prepared, options)
    matches = result["matches"]
    edges = result["edges"]
    shape = result["shape"]

    _apply_observed_speeds(edges, prepared, matches)

    total_s, moving_s, stopped_s, moving_hours = _duration_metrics(prepared)
    raw_distance = _raw_distance_m(prepared)
    road_distance = _road_distance_m(edges)
    max_mph = _max_speed_mps(prepared) * MPS_TO_MPH
    avg_moving_mph = (
        (road_distance / METRES_PER_MILE) / moving_hours if moving_hours > 0 else 0.0
    )

    # Interpolated points are still snapped along the matched route; only
    # genuinely unmatched fixes (car parks, ferries, off-road) lower confidence.
    matched_count = sum(
        1
        for match in matches
        if match and match.get("type") in {"matched", "interpolated"}
    )
    confidence = matched_count / len(prepared) if prepared else 0.0
    low_confidence = _as_float(
        _opt(options, "low_confidence"), "low_confidence", 0.6
    )
    threshold = 0.6 if low_confidence is None else float(low_confidence)

    tol_pct = float(_as_float(_opt(options, "speed_tolerance_pct"), "speed_tolerance_pct", 10.0) or 0.0)
    tol_mph = float(_as_float(_opt(options, "speed_tolerance_mph"), "speed_tolerance_mph", 2.0) or 0.0)
    harsh = float(_as_float(_opt(options, "harsh_brake_mps2"), "harsh_brake_mps2", -3.5) or -3.5)
    rapid = float(_as_float(_opt(options, "rapid_accel_mps2"), "rapid_accel_mps2", 3.0) or 3.0)

    driving = result["costing"] == "auto"
    events: list[dict[str, Any]] = []
    if driving:
        events = _speeding_events(prepared, matches, tol_pct, tol_mph)
        accel_samples = _smooth_accel(_accel_samples(prepared, matches))
        events.extend(_accel_events(accel_samples, harsh, rapid))
        events.sort(key=lambda event: (event["ts_utc"], event["event_type"]))

    lead_in_raw, lead_in_anchor = _leading_unmatched(prepared, matches, first=True)
    lead_out_raw, lead_out_anchor = _leading_unmatched(prepared, matches, first=False)
    lead_in = _lead_geojson(lead_in_raw, lead_in_anchor, before=True) if lead_in_anchor else None
    lead_out = _lead_geojson(lead_out_raw, lead_out_anchor, before=False) if lead_out_anchor else None

    matched_polyline6: str | None = None
    if confidence >= threshold and shape:
        matched_polyline6 = _encode_polyline6(shape)

    places = _option_places(options)
    first_snapped = matches[0].get("snapped") if matches and matches[0] else None
    last_snapped = matches[-1].get("snapped") if matches and matches[-1] else None
    start_place = _resolve_place(
        [first_snapped, {"lat": prepared[0]["lat"], "lon": prepared[0]["lon"]}],
        _clean_str(_opt(options, "start_place")),
        places,
        _fallback_place(prepared, matches, first=True),
    )
    end_place = _resolve_place(
        [last_snapped, {"lat": prepared[-1]["lat"], "lon": prepared[-1]["lon"]}],
        _clean_str(_opt(options, "end_place")),
        places,
        _fallback_place(prepared, matches, first=False),
    )

    point_outputs: list[dict[str, Any]] = []
    limits_by_index: dict[int, float | None] = {
        match["index"]: match.get("speed_limit_mph") for match in matches if match and driving
    }
    for index, raw in enumerate(points):
        if not isinstance(raw, dict):
            raise ValueError(f"point {index} is not a dict")
        output = {key: value for key, value in raw.items()}
        output["speed_limit_mph"] = limits_by_index.get(index)
        point_outputs.append(output)

    trip = {
        "travel_mode": result["costing"],
        "road_distance_m": round(road_distance, 1),
        "raw_distance_m": round(raw_distance, 1),
        "total_duration_s": total_s,
        "moving_duration_s": moving_s,
        "stopped_duration_s": stopped_s,
        "avg_moving_mph": round(avg_moving_mph, 1),
        "max_speed_mph": round(max_mph, 1),
        "matched_polyline6": matched_polyline6,
        "lead_in_geojson": lead_in,
        "lead_out_geojson": lead_out,
        "road_summary_json": _road_summary(edges),
        "match_confidence": round(confidence, 3),
    }
    # Only return place names we actually found, so a trip row that already holds
    # an HA zone label is never overwritten with an empty string.
    if start_place:
        trip["start_place"] = start_place
    if end_place:
        trip["end_place"] = end_place

    return {
        "trip": trip,
        "edges": _edge_output(edges),
        "events": events,
        "points": point_outputs,
    }


def build_raw_trip_result(points: list[dict[str, Any]], options: Any = None) -> dict[str, Any]:
    """Finalise a trip from raw GPS alone, with no Valhalla call.

    Used when map matching is unavailable (no engine, unreachable, or explicitly
    disabled): the trip still lands with honest raw distance and duration
    analytics, ``status="unmatched"`` and an empty edge/event set, while the
    points keep the caller's original order (each gaining a null
    ``speed_limit_mph`` so the shape matches a matched trip).
    """
    prepared = _prepare_points(points)
    if len(prepared) < 2:
        raise ValueError("build_raw_trip_result needs at least 2 points")

    costing = _travel_mode(prepared, options)
    total_s, moving_s, stopped_s, moving_hours = _duration_metrics(prepared)
    raw_distance = _raw_distance_m(prepared)
    max_mph = _max_speed_mps(prepared) * MPS_TO_MPH
    avg_moving_mph = (
        (raw_distance / METRES_PER_MILE) / moving_hours if moving_hours > 0 else 0.0
    )

    places = _option_places(options)
    start_place = _resolve_place(
        [{"lat": prepared[0]["lat"], "lon": prepared[0]["lon"]}],
        _clean_str(_opt(options, "start_place")),
        places,
        None,
    )
    end_place = _resolve_place(
        [{"lat": prepared[-1]["lat"], "lon": prepared[-1]["lon"]}],
        _clean_str(_opt(options, "end_place")),
        places,
        None,
    )

    point_outputs: list[dict[str, Any]] = []
    for index, raw in enumerate(points):
        if not isinstance(raw, dict):
            raise ValueError(f"point {index} is not a dict")
        output = {key: value for key, value in raw.items()}
        output["speed_limit_mph"] = None
        point_outputs.append(output)

    trip: dict[str, Any] = {
        "status": "unmatched",
        "travel_mode": costing,
        "road_distance_m": None,
        "raw_distance_m": round(raw_distance, 1),
        "total_duration_s": total_s,
        "moving_duration_s": moving_s,
        "stopped_duration_s": stopped_s,
        "avg_moving_mph": round(avg_moving_mph, 1),
        "max_speed_mph": round(max_mph, 1),
        "matched_polyline6": None,
        "lead_in_geojson": None,
        "lead_out_geojson": None,
        "road_summary_json": [],
        "match_confidence": None,
    }
    if start_place:
        trip["start_place"] = start_place
    if end_place:
        trip["end_place"] = end_place

    return {
        "trip": trip,
        "edges": [],
        "events": [],
        "points": point_outputs,
    }
