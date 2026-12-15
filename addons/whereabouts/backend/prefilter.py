"""Point pre-filter: accuracy gate, teleport guard and parked starburst suppression."""
from __future__ import annotations

from typing import Any

from .geo import haversine_m

ACCURACY_LIMIT_M = 50.0
TELEPORT_SPEED_MPS = 61.0  # 136 mph
STARBURST_RADIUS_M = 30.0
STARBURST_SPEED_MPS = 1.0
# Untrusted clients can present a phone clock far in the future; accepting such a fix would
# advance the device's "last valid" cursor and silently freeze the trip state machine until
# real time caught up. Anything beyond this skew is treated as an invalid clock, not a fix.
# 15 minutes comfortably covers realistic device clock drift while bounding any freeze.
MAX_FUTURE_SKEW_S = 900
HIGHWAY_ACTIVITIES = {"automotive", "driving", "car", "in_vehicle", "vehicle"}


def is_automotive(activity: str | None) -> bool:
    return bool(activity) and activity.lower() in HIGHWAY_ACTIVITIES


def dedupe_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort chronologically (offline batches can arrive out of order) and dedupe on ts_utc.

    For duplicate timestamps the last point in the payload wins (latest fix for that second).
    """
    by_ts: dict[int, dict[str, Any]] = {}
    for point in points:
        ts = int(point["ts_utc"])
        by_ts[ts] = point
    return [by_ts[ts] for ts in sorted(by_ts)]


def evaluate_point(
    point: dict[str, Any],
    prev_points: list[dict[str, Any]],
    device_state: str,
    *,
    park_anchor: tuple[float, float] | None = None,
    now_ts: int | None = None,
) -> tuple[bool, str | None]:
    """Return (is_valid, reject_reason) for a single point.

    `prev_points` are earlier valid points of the device (chronological), used by the
    teleport guard and the parked starburst suppression.
    """
    if now_ts is not None and int(point["ts_utc"]) - int(now_ts) > MAX_FUTURE_SKEW_S:
        return False, "future"
    accuracy = point.get("accuracy_m")
    if accuracy is not None and accuracy > ACCURACY_LIMIT_M:
        return False, "accuracy"

    # Teleport guard: reject one-off jumps implying > 61 m/s unless the *next* point agrees.
    # We only have prior points here, so a jump is confirmed by comparing the two most
    # recent *consistent* fixes; an isolated outlier is rejected, a genuine fast move keeps
    # its first point once a second consistent sample arrives (handled by caller replay).
    if prev_points:
        prev = prev_points[-1]
        dt = int(point["ts_utc"]) - int(prev["ts_utc"])
        if dt > 0:
            distance = haversine_m(prev["lat"], prev["lon"], point["lat"], point["lon"])
            implied = distance / dt
            if implied > TELEPORT_SPEED_MPS:
                if len(prev_points) < 2:
                    return False, "teleport"
                prior = prev_points[-2]
                prior_implied = haversine_m(
                    prior["lat"], prior["lon"], point["lat"], point["lon"]
                ) / max(1, int(point["ts_utc"]) - int(prior["ts_utc"]))
                if prior_implied > TELEPORT_SPEED_MPS:
                    return False, "teleport"

    # Parked starburst suppression: small wandering while parked and slow, non-automotive.
    if device_state == "PARKED" and park_anchor is not None:
        speed = point.get("speed_mps")
        activity = point.get("activity")
        if (
            (speed is None or speed < STARBURST_SPEED_MPS)
            and not is_automotive(activity)
            and haversine_m(park_anchor[0], park_anchor[1], point["lat"], point["lon"])
            <= STARBURST_RADIUS_M
        ):
            return False, "starburst"

    return True, None
