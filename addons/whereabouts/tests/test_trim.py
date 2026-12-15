from __future__ import annotations

from backend.worker import trim_to_movement

T = 1797287000


def _pts(speeds_and_dt):
    return [
        {"ts_utc": T + i * 4, "lat": 57.648 + i * 0.0002, "lon": -3.32, "speed_mps": s}
        for i, s in enumerate(speeds_and_dt)
    ]


def test_trims_only_the_trailing_parked_run():
    points = _pts([8.0, 8.0, 0.0, 8.0, 8.0, 0.0, 0.0, 0.0])
    ended_at = points[4]["ts_utc"]  # last moving fix before the dwell
    trimmed = trim_to_movement(points, ended_at)
    assert [p["ts_utc"] for p in trimmed] == [p["ts_utc"] for p in points[:5]]


def test_keeps_interior_stops():
    points = _pts([8.0, 0.0, 8.0, 0.0, 0.0])
    trimmed = trim_to_movement(points, points[-1]["ts_utc"])
    assert len(trimmed) == 3  # the interior traffic-light stop survives
    assert trimmed[1]["speed_mps"] == 0.0


def test_never_drops_below_two_points():
    points = _pts([0.0, 0.0, 0.0])
    trimmed = trim_to_movement(points, points[-1]["ts_utc"])
    assert len(trimmed) >= 2


def test_no_end_timestamp_is_a_noop():
    points = _pts([8.0, 0.0, 0.0])
    assert trim_to_movement(points, None) == points
