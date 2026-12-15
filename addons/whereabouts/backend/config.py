"""Add-on configuration: reads HA add-on options (/data/options.json) with safe defaults."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Allowed values for the HA ``list(...)`` schema options. HA persists these as a
# list (usually a single element), so they must be collapsed to the active value.
_UNITS_VALUES = ("imperial", "metric")
_VALHALLA_MODE_VALUES = ("auto", "local", "remote", "off")
_MAP_MODE_VALUES = ("auto", "online", "offline")


@dataclass
class Options:
    valhalla_mode: str = "auto"
    map_mode: str = "auto"
    valhalla_url: str = ""
    pmtiles_path: str = "/share/whereabouts/gb.pmtiles"
    tiles_tar: str = ""
    server_threads: int = 2
    max_cache_size_mb: int = 512
    catalog_url: str = "https://github.com/MS2620/whereabouts/releases/download/catalog/regions.json"
    worker_url: str = "https://whereabouts-region-relay.mauro-sousa97.workers.dev/"
    units: str = "imperial"
    speed_tolerance_pct: float = 10.0
    speed_tolerance_mph: float = 2.0
    trip_dwell_seconds: int = 180
    zone_dwell_seconds: int = 90
    harsh_brake_mps2: float = -3.5
    rapid_accel_mps2: float = 3.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "valhalla_mode": self.valhalla_mode,
            "map_mode": self.map_mode,
            "valhalla_url": self.valhalla_url,
            "pmtiles_path": self.pmtiles_path,
            "tiles_tar": self.tiles_tar,
            "server_threads": self.server_threads,
            "max_cache_size_mb": self.max_cache_size_mb,
            "catalog_url": self.catalog_url,
            "worker_url": self.worker_url,
            "units": self.units,
            "speed_tolerance_pct": self.speed_tolerance_pct,
            "speed_tolerance_mph": self.speed_tolerance_mph,
            "trip_dwell_seconds": self.trip_dwell_seconds,
            "zone_dwell_seconds": self.zone_dwell_seconds,
            "harsh_brake_mps2": self.harsh_brake_mps2,
            "rapid_accel_mps2": self.rapid_accel_mps2,
        }


def _normalise_list_option(value: Any, allowed: tuple[str, ...], default: str) -> str:
    """Collapse HA's ``list(a|b)`` schema value (list or bare string) to one value.

    Anything outside ``allowed`` falls back to ``default`` instead of being trusted,
    so a hand-edited options file can never push an unknown mode downstream.
    """
    if isinstance(value, (list, tuple, set)):
        value = next((v for v in value if v in allowed), None)
    if not isinstance(value, str) or value not in allowed:
        return default
    return value


@dataclass
class Settings:
    data_dir: str = "/data"
    db_path: str = "/data/whereabouts.db"
    ingest_port: int = 8125
    ui_port: int = 8099
    host: str = "0.0.0.0"
    static_dir: str = ""
    options: Options = field(default_factory=Options)
    supervisor_token: str = ""
    ha_url: str = "http://supervisor/core"
    # Only Home Assistant Ingress (the Supervisor at 172.30.32.2) may reach the UI
    # listener. 8099 is deliberately not a published host port; this allow-list stops any
    # other container on the internal Docker network from bypassing HA authentication/MFA,
    # which is the only auth boundary the Ingress UI has.
    # Loopback is trusted too: it is only reachable from inside this container, which keeps
    # local smoke runs working while still blocking other containers on the network.
    ingress_trusted_ips: frozenset[str] = frozenset({"172.30.32.2", "127.0.0.1", "::1"})

    @property
    def async_db_url(self) -> str:
        return "sqlite+aiosqlite:///" + self.db_path.replace("\\", "/")

    @property
    def sync_db_url(self) -> str:
        return "sqlite:///" + self.db_path.replace("\\", "/")

    @property
    def maps_dir(self) -> str:
        """Directory holding downloaded/copied map artefacts (PMTiles, tile tars)."""
        return os.path.join(self.data_dir, "maps")

    @property
    def user_settings_path(self) -> str:
        """Path to the persisted, user-editable Whereabouts settings JSON."""
        return os.path.join(self.data_dir, "whereabouts_settings.json")


def _default_options_path() -> str | None:
    env = os.environ.get("WHEREABOUTS_OPTIONS")
    if env:
        return env
    candidate = Path("/data/options.json")
    if candidate.exists():
        return str(candidate)
    return None


def load_options(path: str | None = None) -> Options:
    opts = Options()
    p = path or _default_options_path()
    if p and Path(p).exists():
        try:
            raw = json.loads(Path(p).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in opts.as_dict():
                    if key in raw and raw[key] is not None:
                        setattr(opts, key, raw[key])
        except Exception:  # pragma: no cover - malformed options must not crash boot
            pass
    # Allow environment overrides (useful for local validation / testing).
    env_map = {
        "WHEREABOUTS_VALHALLA_URL": ("valhalla_url", str),
        "WHEREABOUTS_PMTILES_PATH": ("pmtiles_path", str),
        "WHEREABOUTS_UNITS": ("units", str),
        "WHEREABOUTS_VALHALLA_MODE": ("valhalla_mode", str),
        "WHEREABOUTS_MAP_MODE": ("map_mode", str),
        "WHEREABOUTS_TILES_TAR": ("tiles_tar", str),
        "WHEREABOUTS_CATALOG_URL": ("catalog_url", str),
        "WHEREABOUTS_WORKER_URL": ("worker_url", str),
    }
    for env_key, (attr, caster) in env_map.items():
        if os.environ.get(env_key):
            setattr(opts, attr, caster(os.environ[env_key]))
    # Coerce numeric types in case options.json returned strings, clamping to the
    # schema ranges so a hand-edited options file can never crash a bool/float path.
    opts.speed_tolerance_pct = min(25.0, max(0.0, float(opts.speed_tolerance_pct)))
    opts.speed_tolerance_mph = min(10.0, max(0.0, float(opts.speed_tolerance_mph)))
    opts.trip_dwell_seconds = min(600, max(60, int(opts.trip_dwell_seconds)))
    opts.zone_dwell_seconds = min(300, max(30, int(opts.zone_dwell_seconds)))
    opts.harsh_brake_mps2 = min(-1.5, max(-8.0, float(opts.harsh_brake_mps2)))
    opts.rapid_accel_mps2 = min(8.0, max(1.5, float(opts.rapid_accel_mps2)))
    opts.server_threads = min(4, max(1, int(opts.server_threads)))
    opts.max_cache_size_mb = min(2048, max(256, int(opts.max_cache_size_mb)))
    # HA's ``list(...)`` schemas persist the selection as a list (usually a single
    # element), not a bare string. Collapse each one to the active value and reject
    # anything outside the schema's allowed set.
    opts.units = _normalise_list_option(opts.units, _UNITS_VALUES, "imperial")
    opts.valhalla_mode = _normalise_list_option(opts.valhalla_mode, _VALHALLA_MODE_VALUES, "auto")
    opts.map_mode = _normalise_list_option(opts.map_mode, _MAP_MODE_VALUES, "auto")
    return opts


def load_settings() -> Settings:
    data_dir = os.environ.get("WHEREABOUTS_DATA_DIR", "/data")
    default_db = os.path.join(data_dir, "whereabouts.db")
    legacy_db = os.path.join(data_dir, "roadtrack.db")
    db_path = os.environ.get("WHEREABOUTS_DB") or (
        legacy_db if not os.path.exists(default_db) and os.path.exists(legacy_db) else default_db
    )
    here = Path(__file__).resolve().parent
    default_static = str(here.parent / "static")
    static_dir = os.environ.get("WHEREABOUTS_STATIC_DIR", default_static)
    trusted_env = os.environ.get("WHEREABOUTS_INGRESS_TRUSTED_IPS")
    trusted = (
        frozenset(ip.strip() for ip in trusted_env.split(",") if ip.strip())
        if trusted_env is not None
        else frozenset({"172.30.32.2", "127.0.0.1", "::1"})
    )
    return Settings(
        data_dir=data_dir,
        db_path=db_path,
        ingest_port=int(os.environ.get("WHEREABOUTS_INGEST_PORT", "8125")),
        ui_port=int(os.environ.get("WHEREABOUTS_UI_PORT", "8099")),
        host=os.environ.get("WHEREABOUTS_HOST", "0.0.0.0"),
        static_dir=static_dir,
        options=load_options(),
        supervisor_token=os.environ.get("SUPERVISOR_TOKEN", ""),
        ha_url=os.environ.get("WHEREABOUTS_HA_URL", "http://supervisor/core"),
        ingress_trusted_ips=trusted,
    )
