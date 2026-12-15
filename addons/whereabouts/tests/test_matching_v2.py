"""Worldwide speed limits, remote API-key auth and raw (no-Valhalla) trip finalisation.

This module pins the v2.0 additions to :mod:`backend.matching`:

* ``_limit_mph`` metric round-trip and the worldwide 5 mph imperial bands (both
  the UK and US posted-limit series);
* ``valhalla_api_key`` injection for every mode (``query_api_key``, ``bearer``,
  ``x_api_key``) across ``live_match``, ``match_trip`` and ``locate_road``;
* zero-leak error handling: no ``MatchingError`` message ever contains the key,
  even when the transport (or a chatty server body) echoes the request back;
* ``build_raw_trip_result`` for a GPS-only trip with no Valhalla call.
"""
from __future__ import annotations

import json

import httpx
import pytest

from backend import matching
from backend.geo import encode_polyline6

T0 = 1797287000
API_KEY = "super_secret_key_123"


# ---------------------------------------------------------------------------
# Fixtures and stubs
# ---------------------------------------------------------------------------
def _points(n: int, ts: int = T0, lat: float = 57.648, lon: float = -3.35,
            step: float = 0.00024, dt: int = 4, speed: float = 13.4,
            activity: str = "automotive") -> list[dict]:
    return [
        {
            "ts_utc": ts + i * dt,
            "lat": lat,
            "lon": lon + i * step,
            "accuracy_m": 6.0,
            "speed_mps": speed,
            "bearing_deg": 90.0,
            "activity": activity,
        }
        for i in range(n)
    ]


def _trace_response(points: list[dict], speed_limit_kmh: float = 48) -> dict:
    """A single 3 km edge that matches every input point."""
    shape = [[p["lat"], p["lon"]] for p in points]
    matched = [
        {
            "point": {"lat": p["lat"], "lon": p["lon"]},
            "edge_index": 0,
            "distance_along_edge": 0.0,
            "type": "matched",
        }
        for p in points
    ]
    return {
        "shape": encode_polyline6(shape),
        "edges": [
            {
                "names": ["A96"],
                "length": 3.0,
                "speed_limit": speed_limit_kmh,
                "speed": speed_limit_kmh,
                "road_class": "primary",
                "way_id": 5001,
                "id": 100689568,
                "begin_shape_index": 0,
                "end_shape_index": max(0, len(shape) - 1),
            }
        ],
        "matched_points": matched,
    }


class _Recorder(httpx.AsyncBaseTransport):
    """Records every request and answers with a canned responder."""

    def __init__(self, responder):
        self._responder = responder
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._responder(request)


def _trace_transport(speed_limit_kmh: float = 48) -> _Recorder:
    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        return httpx.Response(
            200, json=_trace_response(payload.get("shape") or [], speed_limit_kmh)
        )

    return _Recorder(respond)


def _locate_transport() -> _Recorder:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"edges": [{"edge_info": {"names": ["Test Road"]}, "distance": 5.0}]}],
        )

    return _Recorder(respond)


def _error_transport(status_code: int) -> _Recorder:
    """A chatty failing server: the body echoes the request URL and auth headers."""

    def respond(request: httpx.Request) -> httpx.Response:
        detail = (
            f"{request.url} auth={request.headers.get('authorization')} "
            f"xkey={request.headers.get('x-api-key')}"
        )
        return httpx.Response(status_code, text=f"internal error: {detail}")

    return _Recorder(respond)


class _ConnectErrorTransport(httpx.AsyncBaseTransport):
    """Transport failure whose httpx message embeds the full request URL."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connection refused: {request.url}")


def _options(transport, **extra) -> dict:
    options = {"valhalla_url": "http://valhalla.test", "http_transport": transport}
    options.update(extra)
    return options


def _auth_options(transport, mode: str, **extra) -> dict:
    return _options(
        transport, valhalla_api_key=API_KEY, valhalla_api_key_mode=mode, **extra
    )


# ---------------------------------------------------------------------------
# Speed limits: metric round-trip
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("kmh", [50, 80, 100, 120, 130])
def test_metric_limit_round_trips_to_exact_kmh(kmh):
    mph = matching._limit_mph(kmh, units="metric")
    assert mph is not None
    assert round(mph * 1.609344) == kmh


def test_metric_limit_none_and_case_insensitive_unit():
    assert matching._limit_mph(None, units="metric") is None
    assert matching._limit_mph(48, units="METRIC") == pytest.approx(29.826, abs=0.001)


# ---------------------------------------------------------------------------
# Speed limits: worldwide imperial bands
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kmh,expected",
    [
        # UK series
        (35, 20),
        (48, 30),
        (64, 40),
        (80, 50),
        (97, 60),
        (113, 70),
        # US series
        (40, 25),
        (56, 35),
        (72, 45),
        (89, 55),
        (105, 65),
        (121, 75),
    ],
)
def test_imperial_limit_maps_uk_and_us_bands(kmh, expected):
    assert matching._limit_mph(kmh, units="imperial") == expected


def test_imperial_is_the_default_unit_and_none_passes_through():
    assert matching._limit_mph(48) == 30
    assert matching._limit_mph(None) is None


def test_legacy_uk_band_helper_is_still_available():
    assert matching._uk_limit_mph(48) == 30
    assert matching._uk_limit_mph(80) == 50
    assert matching._uk_limit_mph(None) is None


def test_edge_limits_default_is_imperial_and_metric_is_honoured():
    assert matching._edge_limits({"speed_limit": 48}) == (30, "posted")
    limit, source = matching._edge_limits({"speed_limit": 50}, units="metric")
    assert source == "posted"
    assert round(limit * 1.609344) == 50


async def test_metric_units_flow_through_match_trip():
    transport = _trace_transport(speed_limit_kmh=100)
    result = await matching.match_trip(
        _points(13), _options(transport, units="metric")
    )
    edge_limit = result["edges"][0]["speed_limit_mph"]
    assert round(edge_limit * 1.609344) == 100
    assert result["points"][0]["speed_limit_mph"] == pytest.approx(edge_limit)


async def test_us_imperial_limit_flows_through_match_trip():
    transport = _trace_transport(speed_limit_kmh=56)  # 56 km/h == 35 mph (US)
    result = await matching.match_trip(_points(13), _options(transport))
    assert result["edges"][0]["speed_limit_mph"] == 35


# ---------------------------------------------------------------------------
# API key injection across every entrypoint and mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["query_api_key", "bearer", "x_api_key"])
@pytest.mark.parametrize("entry", ["live_match", "match_trip", "locate_road"])
async def test_api_key_injected_for_every_entrypoint_and_mode(entry, mode):
    trace = _trace_transport()
    locate = _locate_transport()
    options = _auth_options(trace, mode)

    if entry == "live_match":
        await matching.live_match(_points(13), options)
        request = trace.requests[0]
    elif entry == "match_trip":
        await matching.match_trip(_points(13), options)
        request = trace.requests[0]
    else:
        options = _auth_options(locate, mode)
        assert await matching.locate_road(57.648, -3.35, options) == "Test Road"
        request = locate.requests[0]

    if mode == "query_api_key":
        assert f"api_key={API_KEY}" in str(request.url)
        assert request.headers.get("authorization") is None
        assert request.headers.get("x-api-key") is None
    elif mode == "bearer":
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        assert API_KEY not in str(request.url)
    else:
        assert request.headers["x-api-key"] == API_KEY
        assert API_KEY not in str(request.url)


def test_query_api_key_replaces_existing_parameter_without_duplicating():
    url, headers = matching._auth_request(
        "http://valhalla.test/trace_attributes?foo=1&api_key=old_key",
        {"valhalla_api_key": API_KEY},
    )
    assert headers == {}
    assert "api_key=old_key" not in url
    assert "foo=1" in url
    assert url.count("api_key=") == 1
    assert f"api_key={API_KEY}" in url


def test_no_configured_key_leaves_request_untouched():
    url, headers = matching._auth_request("http://valhalla.test/trace_attributes", {})
    assert url == "http://valhalla.test/trace_attributes"
    assert headers == {}


def test_redact_url_strips_query_fragment_and_userinfo():
    redacted = matching._redact_url(
        "https://user:pass@valhalla.test:8002/trace_attributes?api_key=abc#frag"
    )
    assert redacted == "https://valhalla.test:8002/trace_attributes"


# ---------------------------------------------------------------------------
# Key redaction: no MatchingError may ever carry the key
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["query_api_key", "bearer", "x_api_key"])
@pytest.mark.parametrize("entry", ["live_match", "match_trip", "locate_road"])
async def test_http_500_never_leaks_api_key(entry, mode):
    transport = _error_transport(500)
    options = _auth_options(transport, mode)
    with pytest.raises(matching.MatchingError) as excinfo:
        if entry == "live_match":
            await matching.live_match(_points(13), options)
        elif entry == "match_trip":
            await matching.match_trip(_points(13), options)
        else:
            await matching.locate_road(57.648, -3.35, options)
    message = str(excinfo.value)
    assert API_KEY not in message
    assert f"api_key={API_KEY}" not in message


@pytest.mark.parametrize("mode", ["query_api_key", "bearer", "x_api_key"])
@pytest.mark.parametrize("entry", ["live_match", "match_trip", "locate_road"])
async def test_transport_error_never_leaks_api_key(entry, mode):
    transport = _ConnectErrorTransport()
    options = _auth_options(transport, mode)
    with pytest.raises(matching.MatchingError) as excinfo:
        if entry == "live_match":
            await matching.live_match(_points(13), options)
        elif entry == "match_trip":
            await matching.match_trip(_points(13), options)
        else:
            await matching.locate_road(57.648, -3.35, options)
    message = str(excinfo.value)
    assert API_KEY not in message
    assert "api_key=" not in message


# ---------------------------------------------------------------------------
# Raw / no-Valhalla trip finalisation
# ---------------------------------------------------------------------------
def test_build_raw_trip_result_is_unmatched_with_raw_analytics():
    points = _points(12)
    result = matching.build_raw_trip_result(points)
    trip = result["trip"]
    assert trip["status"] == "unmatched"
    assert trip["road_distance_m"] is None
    assert trip["raw_distance_m"] > 0
    assert trip["total_duration_s"] == 11 * 4
    assert trip["moving_duration_s"] > 0
    assert trip["max_speed_mph"] > 0
    assert trip["matched_polyline6"] is None
    assert trip["lead_in_geojson"] is None
    assert trip["lead_out_geojson"] is None
    assert trip["road_summary_json"] == []
    assert trip["match_confidence"] is None
    assert result["edges"] == []
    assert result["events"] == []


def test_build_raw_trip_result_uses_ha_places_for_start_and_end():
    places = [
        {"name": "Home", "lat": 57.648, "lon": -3.35, "radius_m": 150.0},
        {"name": "Work", "lat": 57.648, "lon": -3.35 + 11 * 0.00024, "radius_m": 150.0},
    ]
    result = matching.build_raw_trip_result(_points(12), {"places": places})
    assert result["trip"]["start_place"] == "Home"
    assert result["trip"]["end_place"] == "Work"


def test_build_raw_trip_result_honours_explicit_place_names():
    result = matching.build_raw_trip_result(
        _points(6), {"start_place": "Depot", "end_place": "Yard"}
    )
    assert result["trip"]["start_place"] == "Depot"
    assert result["trip"]["end_place"] == "Yard"


def test_build_raw_trip_result_preserves_input_order_and_nulls_limit():
    ordered = _points(6)
    shuffled = [ordered[3], ordered[0], ordered[5], ordered[1], ordered[4], ordered[2]]
    result = matching.build_raw_trip_result(shuffled)
    assert [p["ts_utc"] for p in result["points"]] == [p["ts_utc"] for p in shuffled]
    assert all(p["speed_limit_mph"] is None for p in result["points"])


def test_build_raw_trip_result_detects_travel_mode():
    walk = _points(10, speed=1.4, activity="walking")
    trip = matching.build_raw_trip_result(walk)["trip"]
    assert trip["travel_mode"] == "pedestrian"


def test_build_raw_trip_result_needs_at_least_two_points():
    with pytest.raises(ValueError):
        matching.build_raw_trip_result(_points(1))
