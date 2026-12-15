"""The worldwide Geofabrik region catalog: schema, lookup and point suggestions."""
from __future__ import annotations

import pytest

from backend import regions_catalog as rc

VALID_CONTINENTS = {"Europe", "North America", "Oceania", "South America", "Asia", "Africa"}


def test_catalog_has_enough_regions_and_unique_ids():
    regions = rc.all_regions()
    assert len(regions) >= 160
    ids = [item["id"] for item in regions]
    assert len(ids) == len(set(ids))


def test_every_region_matches_schema():
    for item in rc.all_regions():
        assert set(item) >= {"id", "name", "continent", "parent", "bbox", "pbf_url", "est_pbf_mb", "est_ram_gb", "seed_popular"}
        rid = item["id"]
        assert isinstance(rid, str) and rid and not rid.startswith("/") and not rid.endswith("/")
        assert "/" in rid
        assert isinstance(item["name"], str) and item["name"].strip()
        assert item["continent"] in VALID_CONTINENTS
        assert item["parent"] is None or isinstance(item["parent"], str)

        bbox = item["bbox"]
        assert isinstance(bbox, list) and len(bbox) == 4
        min_lon, min_lat, max_lon, max_lat = bbox
        assert -180 <= min_lon < max_lon <= 180, rid
        assert -90 <= min_lat < max_lat <= 90, rid

        assert item["pbf_url"] == f"https://download.geofabrik.de/{rid}-latest.osm.pbf", rid
        assert isinstance(item["est_pbf_mb"], int) and item["est_pbf_mb"] > 0, rid
        assert isinstance(item["est_ram_gb"], (int, float)) and item["est_ram_gb"] >= 1.5, rid
        assert item["est_ram_gb"] == round(max(2.0, item["est_pbf_mb"] / 120.0), 1), rid
        assert isinstance(item["seed_popular"], bool)


def test_us_states_and_canadian_provinces_are_present():
    ids = {item["id"] for item in rc.all_regions()}
    for slug in ("california", "texas", "florida", "new-york", "alaska", "hawaii", "district-of-columbia", "puerto-rico", "wyoming"):
        assert f"north-america/us/{slug}" in ids
    for slug in (
        "ontario",
        "quebec",
        "british-columbia",
        "alberta",
        "manitoba",
        "saskatchewan",
        "nova-scotia",
        "new-brunswick",
        "newfoundland-and-labrador",
        "prince-edward-island",
    ):
        assert f"north-america/canada/{slug}" in ids


@pytest.mark.parametrize(
    ("lat", "lon", "expected_top"),
    [
        (51.5074, -0.1278, "europe/great-britain/england/greater-london"),
        (38.7223, -9.1393, "europe/portugal"),
        (30.2672, -97.7431, "north-america/us/texas"),
        (35.6762, 139.6503, "asia/japan"),
        (-33.8688, 151.2093, "australia-oceania/australia"),
    ],
)
def test_suggest_regions_for_point_returns_tightest_match_first(lat, lon, expected_top):
    suggestions = rc.suggest_regions_for_point(lat, lon)
    assert suggestions, f"no region suggested for {lat},{lon}"
    assert suggestions[0]["id"] == expected_top
    # Suggestions are ordered from smallest bbox area to largest.
    areas = [(b[2] - b[0]) * (b[3] - b[1]) for b in (item["bbox"] for item in suggestions)]
    assert areas == sorted(areas)


def test_suggest_regions_for_london_includes_broader_context():
    ids = [item["id"] for item in rc.suggest_regions_for_point(51.5074, -0.1278)]
    assert "europe/great-britain/england" in ids
    assert "europe/great-britain" in ids


def test_suggest_regions_for_point_in_the_ocean_is_empty():
    assert rc.suggest_regions_for_point(0.0, 0.0) == []


def test_bbox_center_and_zoom():
    result = rc.bbox_center_and_zoom([-9.55, 36.95, -6.18, 42.16])
    assert result["center"] == [round((-9.55 - 6.18) / 2, 4), round((36.95 + 42.16) / 2, 4)]
    assert 3.5 <= result["zoom"] <= 10.5

    small = rc.bbox_center_and_zoom([-0.51, 51.28, 0.33, 51.70])
    large = rc.bbox_center_and_zoom([-141.0, 41.68, -52.62, 83.11])
    world = rc.bbox_center_and_zoom([-180.0, -90.0, 180.0, 90.0])
    assert small["zoom"] > large["zoom"] > world["zoom"]
    assert small["zoom"] == 10.5
    assert world["zoom"] == 3.5
    assert 3.5 <= large["zoom"] <= 10.5
    with pytest.raises(ValueError):
        rc.bbox_center_and_zoom([10.0, 10.0, 5.0, 5.0])


def test_is_valid_region_id_and_get_region():
    assert rc.is_valid_region_id("europe/portugal")
    assert rc.is_valid_region_id("north-america/us/california")
    assert not rc.is_valid_region_id("europe/atlantis")
    assert not rc.is_valid_region_id("")
    assert rc.get_region("europe/portugal")["name"] == "Portugal"
    assert rc.get_region("europe/atlantis") is None


def test_all_regions_returns_copies():
    first = rc.all_regions()
    first[0]["name"] = "mutated"
    first[0]["bbox"].append(999)
    assert rc.all_regions()[0]["name"] != "mutated"
    assert len(rc.all_regions()[0]["bbox"]) == 4


def test_seed_popular_regions():
    popular = rc.seed_popular_regions()
    assert len(popular) >= 30
    assert all(item["seed_popular"] is True for item in popular)
    ids = {item["id"] for item in popular}
    assert "europe/portugal" in ids
    assert "north-america/us/california" in ids
    assert "australia-oceania/australia" in ids
    assert "asia/japan" in ids
    assert "south-america/brazil" in ids
    assert "africa/south-africa" in ids
