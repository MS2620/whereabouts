"""Geometry helpers: haversine distance, bearing and Polyline6 codec."""
from __future__ import annotations

import math

EARTH_RADIUS_M = 6371008.8
MPS_TO_MPH = 2.2369362920544
KMH_TO_MPH = 0.621371
MILES_PER_M = 1 / 1609.344


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 to point 2, degrees clockwise from north."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def decode_polyline6(encoded: str, precision: int = 6) -> list[list[float]]:
    """Decode a Valhalla Polyline6 string into [lat, lon] pairs."""
    if not encoded:
        return []
    factor = float(10 ** precision)
    coords: list[list[float]] = []
    index = 0
    lat = 0
    lon = 0
    length = len(encoded)
    while index < length:
        for target in ("lat", "lon"):
            result = 0
            shift = 0
            while True:
                if index >= length:
                    raise ValueError("truncated polyline")
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if target == "lat":
                lat += delta
            else:
                lon += delta
        coords.append([lat / factor, lon / factor])
    return coords


def encode_polyline6(coords: list[list[float]], precision: int = 6) -> str:
    """Encode [lat, lon] pairs to a Polyline6 string."""
    factor = int(10 ** precision)
    output: list[str] = []
    prev_lat = 0
    prev_lon = 0

    def _encode(value: int) -> str:
        value = ~(value << 1) if value < 0 else (value << 1)
        chunks: list[str] = []
        while value >= 0x20:
            chunks.append(chr((0x20 | (value & 0x1F)) + 63))
            value >>= 5
        chunks.append(chr(value + 63))
        return "".join(chunks)

    for lat, lon in coords:
        lat_i = int(round(lat * factor))
        lon_i = int(round(lon * factor))
        output.append(_encode(lat_i - prev_lat))
        output.append(_encode(lon_i - prev_lon))
        prev_lat, prev_lon = lat_i, lon_i
    return "".join(output)


def speed_mps_to_mph(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value) * MPS_TO_MPH, 1)


def metres_to_miles(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value) * MILES_PER_M, 2)
