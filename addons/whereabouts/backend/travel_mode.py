"""What a single fix says about how someone is travelling."""
from __future__ import annotations

from .prefilter import is_automotive

AUTO = "auto"
BICYCLE = "bicycle"
PEDESTRIAN = "pedestrian"

FOOT_MAX_MPS = 4.5  # nobody walks or jogs faster for long
WHEELS_MIN_MPS = 7.0
CYCLE_MAX_MPS = 14.0

FOOT_ACTIVITIES = {"walking", "running", "on_foot"}
CYCLE_ACTIVITIES = {"cycling", "on_bicycle"}


def match_options(mode: str | None) -> dict[str, str]:
    """Matcher options for a known walk or ride; for drives the matcher checks for itself."""
    return {"travel_mode": mode} if mode in (BICYCLE, PEDESTRIAN) else {}


def point_mode(activity: str | None, speed_mps: float | None) -> str | None:
    """Travel mode one fix points to, or None when it says nothing either way."""
    label = (activity or "").lower()
    if is_automotive(label):
        return AUTO
    if label in FOOT_ACTIVITIES and (speed_mps is None or speed_mps <= FOOT_MAX_MPS):
        return PEDESTRIAN
    if label in CYCLE_ACTIVITIES:
        return BICYCLE if speed_mps is None or speed_mps <= CYCLE_MAX_MPS else AUTO
    # Too fast for the label (a phone handled in a moving car), or no useful label.
    return AUTO if speed_mps is not None and speed_mps > WHEELS_MIN_MPS else None
