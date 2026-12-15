#!/usr/bin/env python3
"""Sync the cloud worker's allowed Geofabrik regions from the backend catalog.

Source of truth: addons/whereabouts/backend/data/geofabrik_regions.json
Generated file:  cloud/worker/src/allowed_regions.json

Usage:
    python tools/sync_allowed_regions.py           # validate + write
    python tools/sync_allowed_regions.py --check   # validate + verify in sync
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = REPO_ROOT / "addons" / "whereabouts" / "backend" / "data" / "geofabrik_regions.json"
TARGET_PATH = REPO_ROOT / "cloud" / "worker" / "src" / "allowed_regions.json"

PBF_URL_PREFIX = "https://download.geofabrik.de/"
VALID_CONTINENTS = {
    "Europe",
    "North America",
    "Oceania",
    "South America",
    "Asia",
    "Africa",
}


def load_source(path: Path = SOURCE_PATH) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array")
    return data


def validate_regions(rows: list[dict[str, Any]]) -> list[str]:
    """Return a list of human-readable validation errors (empty when valid)."""
    errors: list[str] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        label = f"entry[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{label}: not an object")
            continue
        rid = row.get("id")
        if not isinstance(rid, str) or not rid or rid.startswith("/") or rid.endswith("/"):
            errors.append(f"{label}: invalid id {rid!r}")
            continue
        label = f"'{rid}'"
        if rid in seen:
            errors.append(f"{label}: duplicate id")
        seen.add(rid)

        bbox = row.get("bbox")
        if (
            not isinstance(bbox, list)
            or len(bbox) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox)
        ):
            errors.append(f"{label}: bbox must be [min_lon, min_lat, max_lon, max_lat]")
        else:
            min_lon, min_lat, max_lon, max_lat = bbox
            if not (-180.0 <= min_lon < max_lon <= 180.0):
                errors.append(f"{label}: longitude out of range or not ascending: {bbox!r}")
            if not (-90.0 <= min_lat < max_lat <= 90.0):
                errors.append(f"{label}: latitude out of range or not ascending: {bbox!r}")

        expected_url = f"{PBF_URL_PREFIX}{rid}-latest.osm.pbf"
        if row.get("pbf_url") != expected_url:
            errors.append(f"{label}: pbf_url must be {expected_url!r}")

        mb = row.get("est_pbf_mb")
        if isinstance(mb, bool) or not isinstance(mb, (int, float)) or mb <= 0:
            errors.append(f"{label}: est_pbf_mb must be positive, got {mb!r}")

        ram = row.get("est_ram_gb")
        if isinstance(ram, bool) or not isinstance(ram, (int, float)) or ram < 1.5:
            errors.append(f"{label}: est_ram_gb must be >= 1.5, got {ram!r}")

        if row.get("continent") not in VALID_CONTINENTS:
            errors.append(f"{label}: unknown continent {row.get('continent')!r}")
    if not rows:
        errors.append("catalog is empty")
    return errors


def build_allowed_regions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    regions = {
        row["id"]: {
            "name": row["name"],
            "continent": row["continent"],
            "pbf_url": row["pbf_url"],
            "est_pbf_mb": row["est_pbf_mb"],
            "est_ram_gb": row["est_ram_gb"],
        }
        for row in sorted(rows, key=lambda item: item["id"])
    }
    return {"regions": regions}


def render(rows: list[dict[str, Any]]) -> str:
    return json.dumps(build_allowed_regions(rows), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="verify the target file is in sync without writing")
    args = parser.parse_args(argv)

    rows = load_source()
    errors = validate_regions(rows)
    if errors:
        print(f"Invalid region catalog ({len(errors)} error(s)):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    output = render(rows)

    if args.check:
        if not TARGET_PATH.exists():
            print(f"OUT OF SYNC: {TARGET_PATH} is missing; run tools/sync_allowed_regions.py", file=sys.stderr)
            return 1
        current = TARGET_PATH.read_text(encoding="utf-8")
        if current != output:
            print(f"OUT OF SYNC: {TARGET_PATH} differs from the catalog; run tools/sync_allowed_regions.py", file=sys.stderr)
            return 1
        print(f"OK: {TARGET_PATH} is in sync ({len(rows)} regions)")
        return 0

    TARGET_PATH.parent.mkdir(parents=True, exist_ok=True)
    TARGET_PATH.write_text(output, encoding="utf-8", newline="\n")
    print(f"Wrote {TARGET_PATH} ({len(rows)} regions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
