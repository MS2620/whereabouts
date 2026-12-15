"""User-editable settings for the Whereabouts add-on (persisted in /data).

These are the choices a household makes in the Whereabouts UI (map mode, routing
source, selected/installed region, remote Valhalla credentials).  They are kept
separate from the Supervisor-managed add-on options so they can be changed at
runtime without editing ``/data/options.json``.

The remote Valhalla API key is a secret: it is persisted on disk (mode 0600) but
must never leave the host through the API.  ``UserSettings.public_dict`` is the
only shape the UI sees; it redacts the key and exposes a boolean instead.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

MAP_MODES = ("online", "offline")
VALHALLA_MODES = ("local", "remote", "off")
API_KEY_MODES = ("query_api_key", "bearer", "x_api_key")
UNITS_VALUES = ("imperial", "metric")

APP_SETTING_RANGES: dict[str, tuple[type[int] | type[float], float, float]] = {
    "speed_tolerance_pct": (float, 0.0, 25.0),
    "speed_tolerance_mph": (float, 0.0, 10.0),
    "trip_dwell_seconds": (int, 60, 600),
    "zone_dwell_seconds": (int, 30, 300),
    "harsh_brake_mps2": (float, -8.0, -1.5),
    "rapid_accel_mps2": (float, 1.5, 8.0),
}

_SECRET_FIELD = "remote_valhalla_api_key"


@dataclass
class UserSettings:
    map_mode: str | None = None  # "online" | "offline" | None (follow add-on option)
    online_style_url: str = ""
    valhalla_mode: str | None = None  # "local" | "remote" | "off" | None
    remote_valhalla_url: str = ""
    remote_valhalla_api_key: str = ""
    remote_api_key_mode: str = "query_api_key"  # "query_api_key" | "bearer" | "x_api_key"
    # Live (per-request) matching against a remote Valhalla is opt-in: it sends trip
    # geometry off-device, so the default is strictly off.
    remote_live_matching: bool = False
    selected_region_id: str | None = None
    installed_valhalla_region: str | None = None
    installed_pmtiles_region: str | None = None
    pmtiles_version: int = 1
    setup_dismissed: bool = False
    units: str | None = None  # "imperial" | "metric" | None (follow add-on option)
    speed_tolerance_pct: float | None = None
    speed_tolerance_mph: float | None = None
    trip_dwell_seconds: int | None = None
    zone_dwell_seconds: int | None = None
    harsh_brake_mps2: float | None = None
    rapid_accel_mps2: float | None = None

    @classmethod
    def from_dict(cls, data: Any) -> "UserSettings":
        """Build a UserSettings from a decoded JSON object, validating types/enums.

        Missing, unknown or invalid values fall back to the dataclass defaults so a
        hand-edited or corrupt settings file can never crash the add-on.
        """
        defaults = cls()
        if not isinstance(data, dict):
            return defaults
        out: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in data:
                continue
            value = _coerce_field(f.name, data[f.name], getattr(defaults, f.name))
            out[f.name] = value
        return cls(**out)

    def public_dict(self) -> dict[str, Any]:
        """Return a UI-safe copy without the remote API key secret."""
        d = asdict(self)
        d["has_remote_api_key"] = bool(self.remote_valhalla_api_key)
        d.pop(_SECRET_FIELD, None)
        return d


def _coerce_field(name: str, value: Any, default: Any) -> Any:
    """Validate/normalise one raw field value, returning ``default`` when invalid."""
    if name == "map_mode":
        return value if value in (None, *MAP_MODES) else default
    if name == "valhalla_mode":
        return value if value in (None, *VALHALLA_MODES) else default
    if name == "remote_api_key_mode":
        return value if value in API_KEY_MODES else default
    if name == "remote_live_matching":
        return value if isinstance(value, bool) else default
    if name == "setup_dismissed":
        return value if isinstance(value, bool) else default
    if name == "pmtiles_version":
        if isinstance(value, bool) or not isinstance(value, int):
            return default
        return value if value >= 1 else default
    if name in ("selected_region_id", "installed_valhalla_region", "installed_pmtiles_region"):
        if value is None:
            return None
        return value if isinstance(value, str) else default
    if name == "units":
        return value if value in (None, *UNITS_VALUES) else default
    if name in APP_SETTING_RANGES:
        if value is None:
            return None
        if isinstance(value, bool):
            return default
        typ, lo, hi = APP_SETTING_RANGES[name]
        if typ is int:
            if not isinstance(value, int) or not (lo <= value <= hi):
                return default
            return int(value)
        if not isinstance(value, (int, float)):
            return default
        num = float(value)
        if not math.isfinite(num) or not (lo <= num <= hi):
            return default
        return num
    # Remaining fields are plain strings.
    if isinstance(value, str):
        return value
    return default


def load_user_settings(path: str | Path) -> UserSettings:
    """Load settings from ``path``; return defaults on missing/corrupt JSON."""
    try:
        text = Path(path).read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, ValueError, TypeError):
        return UserSettings()
    return UserSettings.from_dict(data)


def save_user_settings(path: str | Path, settings: UserSettings) -> None:
    """Atomically write ``settings`` to ``path`` via a temp file + rename.

    The containing directory is created if needed, the file is written 0600 (it can
    hold a remote API key) and the final rename is atomic so a crash mid-write never
    leaves a half-written settings file behind.
    """
    path = Path(path)
    parent = path.parent
    if parent and not parent.exists():
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(parent or "."), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(settings), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - best effort on non-POSIX filesystems
        pass
