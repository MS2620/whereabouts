#!/usr/bin/env python3
"""Validate a decoded Valhalla /trace_attributes response for Whereabouts.

Reads a JSON response on stdin or from a file argument and checks the fields
the Phase 0 smoke test depends on:

  * shape decodes as Polyline6 (precision 6) to the sample A96 nodes
  * edges carry road names, speed limits and shape indices
  * matched_points use matched/interpolated/unmatched types and edge indices
  * confidence_score is present

Exits 0 on success and 1 on the first batch of failures. Prints a short report
to stdout that the smoke scripts relay.

This module is only used offline; it never talks to the network.
"""
from __future__ import annotations

import json
import math
import sys

# Sample A96 / Alexandra Road nodes near Elgin (OSM ways 1205469041,
# 109713055).  The trace fixture walks these points; a correct map snap at
# precision 6 must land very close to them.
EXPECTED_START = (57.6502147, -3.3147866)
EXPECTED_END = (57.6497120, -3.3101243)


def decode_polyline(encoded: str, precision: int = 6):
    factor = 10 ** precision
    points = []
    index = 0
    lat = lon = 0
    while index < len(encoded):
        values = []
        for _ in range(2):
            shift = 0
            result = 0
            while True:
                if index >= len(encoded):
                    raise ValueError("truncated polyline")
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else (result >> 1))
        lat += values[0]
        lon += values[1]
        points.append((lat / factor, lon / factor))
    return points


def metres(a, b) -> float:
    radius = 6371008.8
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(h))


def validate(payload, tolerance_m: float = 60.0) -> list[str]:
    problems: list[str] = []
    if not isinstance(payload, dict):
        return ["response is not a JSON object"]

    shape = payload.get("shape")
    if not isinstance(shape, str) or len(shape) < 4:
        problems.append("missing or empty 'shape' (Polyline6 expected)")
        points = []
    else:
        try:
            points = decode_polyline(shape, precision=6)
        except ValueError as exc:
            problems.append(f"shape is not valid Polyline6: {exc}")
            points = []
        if points:
            start_gap = metres(points[0], EXPECTED_START)
            end_gap = metres(points[-1], EXPECTED_END)
            if start_gap > tolerance_m:
                problems.append(f"shape start is {start_gap:.0f} m from the expected A96 node")
            if end_gap > tolerance_m:
                problems.append(f"shape end is {end_gap:.0f} m from the expected A96 node")
            if len(points) < 2:
                problems.append("shape decoded to fewer than 2 points")

    edges = payload.get("edges")
    if not isinstance(edges, list) or not edges:
        problems.append("missing or empty 'edges'")
        edges = []
    names = set()
    clamped_speed_limits = []
    for number, edge in enumerate(edges):
        if not isinstance(edge, dict):
            problems.append(f"edge {number} is not an object")
            continue
        edge_names = edge.get("names") or []
        if not isinstance(edge_names, list) or not edge_names:
            problems.append(f"edge {number} has no 'names'")
        else:
            names.update(str(name) for name in edge_names)
        limit = edge.get("speed_limit")
        if limit is None:
            problems.append(f"edge {number} has no 'speed_limit' (check filter attributes and base tiles)")
        elif limit == "unlimited":
            pass
        elif isinstance(limit, (int, float)):
            if limit <= 0:
                problems.append(f"edge {number} has a non-positive speed_limit")
            else:
                clamped_speed_limits.append(float(limit))
        else:
            problems.append(f"edge {number} speed_limit has unexpected type {type(limit).__name__}")
        for key in ("begin_shape_index", "end_shape_index"):
            if not isinstance(edge.get(key), int):
                problems.append(f"edge {number} is missing '{key}'")
        if not isinstance(edge.get("way_id"), int):
            problems.append(f"edge {number} is missing 'way_id'")

    if edges and not any(name in names for name in ("A96", "Alexandra Road")):
        problems.append(f"edge names {sorted(names)} do not include the sample A96 / Alexandra Road")

    matched = payload.get("matched_points")
    if not isinstance(matched, list) or not matched:
        problems.append("missing or empty 'matched_points'")
        matched = []
    matched_count = 0
    for number, point in enumerate(matched):
        kind = point.get("type") if isinstance(point, dict) else None
        if kind not in ("matched", "interpolated", "unmatched"):
            problems.append(f"matched_points[{number}] has unexpected type {kind!r}")
        elif kind == "matched":
            matched_count += 1
            if not isinstance(point.get("edge_index"), int):
                problems.append(f"matched_points[{number}] is matched but has no edge_index")
        if "lat" not in point or "lon" not in point:
            problems.append(f"matched_points[{number}] is missing lat/lon")

    confidence = payload.get("confidence_score")
    if not isinstance(confidence, (int, float)) or not 0.0 <= float(confidence) <= 1.0:
        problems.append("missing or out-of-range 'confidence_score'")

    if points:
        print(
            f"shape: {len(points)} points, "
            f"{metres(points[0], EXPECTED_START):.0f} m from start node, "
            f"{metres(points[-1], EXPECTED_END):.0f} m from end node"
        )
    if edges:
        shown = ", ".join(sorted(names)) or "(none)"
        limit_text = ""
        if clamped_speed_limits:
            limit_text = f", speed_limit {min(clamped_speed_limits):.0f}-{max(clamped_speed_limits):.0f} km/h"
        print(f"edges: {len(edges)} ({shown}{limit_text})")
    if matched:
        print(f"matched_points: {len(matched)} ({matched_count} matched)")
    if isinstance(confidence, (int, float)):
        print(f"confidence_score: {float(confidence):.2f}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("usage: validate_trace_response.py [response.json]", file=sys.stderr)
        return 3
    try:
        if len(argv) == 2:
            with open(argv[1], encoding="utf-8") as handle:
                payload = json.load(handle)
        else:
            payload = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"could not read response: {exc}", file=sys.stderr)
        return 1
    problems = validate(payload)
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    print("OK: trace_attributes response looks correct")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
