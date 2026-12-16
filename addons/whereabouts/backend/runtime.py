"""Shared runtime: engine, sessions, broadcaster, device state cache and HA zone sync."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from . import regions_catalog as rc
from .broadcast import Broadcaster
from .config import Settings
from .db import make_engine, make_session_factory
from .integration import HaClient, MatchingClient
from .models import Trip
from .state_machine import DeviceState, PARKED
from .store import get_device, list_devices, list_places, live_devices, place_dict
from .user_settings import UserSettings, load_user_settings, save_user_settings
from .valhalla_manager import ValhallaManager

log = logging.getLogger("whereabouts.runtime")

ZONE_SYNC_INTERVAL_S = 300

DEFAULT_MAP_CENTER: dict[str, Any] = {"center": [-4.0, 55.3], "zoom": 4.9}
DEFAULT_PMTILES_PATH = "/share/whereabouts/gb.pmtiles"
LEGACY_PMTILES_PATH = "/share/roadtrack/gb.pmtiles"

# Remove a map job from the snapshot's active slot once it has finished.
PENDING_REMATCH_STATUSES = ("match_failed", "unmatched")


class Runtime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.options = settings.options
        self.engine = make_engine(settings.async_db_url)
        self.session_factory = make_session_factory(self.engine)
        self.broadcaster = Broadcaster()
        self.matching = MatchingClient()
        self.ha = HaClient()
        settings_path = Path(settings.user_settings_path)
        legacy_settings = Path(settings.data_dir) / "roadtrack_settings.json"
        if settings_path.is_file():
            self.user_settings: UserSettings = load_user_settings(settings_path)
        elif legacy_settings.is_file():
            self.user_settings = load_user_settings(legacy_settings)
        else:
            self.user_settings = load_user_settings(settings_path)
        self.valhalla = ValhallaManager(
            data_dir=settings.data_dir,
            maps_dir=settings.maps_dir,
            configured_tiles_tar=settings.options.tiles_tar,
            server_threads=settings.options.server_threads,
            max_cache_size_mb=settings.options.max_cache_size_mb,
        )
        self.device_states: dict[int, DeviceState] = {}
        self.zones: list[dict[str, Any]] = []
        self.trip_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.ingest_lock = asyncio.Lock()
        self._publish_lock = asyncio.Lock()
        self._zone_task: asyncio.Task | None = None
        # At most one background road lookup per device (see backend.roads).
        self.road_tasks: dict[int, asyncio.Task] = {}
        # Imported lazily below to keep the module graph acyclic.
        from .map_manager import MapManager

        self.maps = MapManager(self)

    # ------------------------------------------------------------------ clock
    @staticmethod
    def now_ts() -> int:
        import time

        return int(time.time())

    # ------------------------------------------------------------- map settings
    def save_user_settings(self) -> None:
        save_user_settings(self.settings.user_settings_path, self.user_settings)

    def effective_pmtiles_path(self) -> Path | None:
        """The offline visual map in use: a user-installed region, then the legacy path."""
        primary = Path(self.settings.maps_dir) / "region.pmtiles"
        try:
            if primary.is_file():
                return primary
        except OSError:
            pass
        legacy = str(self.options.pmtiles_path or "").strip()
        candidates: list[str] = []
        if legacy:
            candidates.append(legacy)
        if legacy == DEFAULT_PMTILES_PATH and LEGACY_PMTILES_PATH not in candidates:
            candidates.append(LEGACY_PMTILES_PATH)
        for candidate in candidates:
            path = Path(candidate)
            try:
                if path.is_file():
                    return path
            except OSError:
                pass
        return None

    def pmtiles_available(self) -> bool:
        return self.effective_pmtiles_path() is not None

    def effective_map_mode(self) -> str:
        mode = self.user_settings.map_mode or self.options.map_mode
        if mode in ("online", "offline"):
            return mode
        return "offline" if self.pmtiles_available() else "online"

    def remote_valhalla_url(self) -> str:
        return (self.user_settings.remote_valhalla_url or self.options.valhalla_url or "").strip()

    def effective_valhalla_mode(self) -> str:
        mode = self.user_settings.valhalla_mode or self.options.valhalla_mode
        if mode in ("local", "remote", "off"):
            return mode
        # "auto": prefer the embedded service whenever local capability exists.
        if (
            self.user_settings.installed_valhalla_region
            or self.valhalla.ready
            or self.valhalla.state in ("ready", "starting")
        ):
            return "local"
        if os.environ.get("WHEREABOUTS_MATCHING_MODULE"):
            return "local"
        try:
            if self.valhalla.resolve_tiles_path() is not None:
                return "local"
        except Exception:  # pragma: no cover - defensive
            pass
        if self.remote_valhalla_url():
            return "remote"
        return "off"

    # ------------------------------------------------------------------ options
    # Plan-pinned tuning defaults (plan pp.9-10). Passed explicitly because the matcher's
    # optional integer keys are treated as required when absent.
    MATCH_DEFAULTS: dict[str, Any] = {
        "live_points": 20,
        "trail_limit": 250,
        "chunk_points": 1200,
        "chunk_overlap": 50,
        "single_chunk_points": 1500,
        "gps_accuracy": 10.0,
        "search_radius": 45.0,
        "breakage_distance": 2000.0,
        "interpolation_distance": 10.0,
        "turn_penalty_factor": 200,
    }

    APP_SETTING_KEYS: tuple[str, ...] = (
        "units",
        "speed_tolerance_pct",
        "speed_tolerance_mph",
        "trip_dwell_seconds",
        "zone_dwell_seconds",
        "harsh_brake_mps2",
        "rapid_accel_mps2",
    )

    def effective_options(self) -> dict[str, Any]:
        """Add-on options overlaid with any live in-app user overrides."""
        opts = self.options.as_dict()
        user = self.user_settings
        for key in self.APP_SETTING_KEYS:
            override = getattr(user, key, None)
            if override is not None:
                opts[key] = override
        return opts

    def effective_units(self) -> str:
        return str(self.user_settings.units or self.options.units)

    def effective_trip_dwell_seconds(self) -> int:
        override = self.user_settings.trip_dwell_seconds
        return int(override) if override is not None else int(self.options.trip_dwell_seconds)

    def effective_zone_dwell_seconds(self) -> int:
        override = self.user_settings.zone_dwell_seconds
        return int(override) if override is not None else int(self.options.zone_dwell_seconds)

    def app_settings_payload(self) -> dict[str, Any]:
        """Current effective values, in-app overrides, and HA option defaults."""
        defaults_all = self.options.as_dict()
        effective = self.effective_options()
        user = self.user_settings
        return {
            "values": {k: effective[k] for k in self.APP_SETTING_KEYS},
            "overrides": {k: getattr(user, k, None) for k in self.APP_SETTING_KEYS},
            "defaults": {k: defaults_all[k] for k in self.APP_SETTING_KEYS},
        }

    @staticmethod
    def _injected_transport(options: Any) -> bool:
        if not isinstance(options, dict):
            return False
        return options.get("http_transport") is not None or options.get("client") is not None

    def should_run_live_matching(self, options: Any = None) -> bool:
        """Whether a per-fix trace match should be attempted right now."""
        mode = self.effective_valhalla_mode()
        opts = options if isinstance(options, dict) else {}
        injected = self._injected_transport(opts)
        if mode == "remote":
            return bool(self.remote_valhalla_url()) and bool(
                self.user_settings.remote_live_matching
            )
        if mode == "local":
            return bool(
                self.valhalla.ready
                or os.environ.get("WHEREABOUTS_MATCHING_MODULE")
                or injected
            )
        # Mode "off": only the documented test escape hatches may still match.
        explicit_off = (
            self.user_settings.valhalla_mode == "off"
            or self.options.valhalla_mode == "off"
            or opts.get("valhalla_mode") == "off"
        )
        return bool(injected and not explicit_off)

    def should_run_trip_matching(self, options: Any = None) -> bool:
        """Whether finalisation should call Valhalla (otherwise raw GPS metrics only)."""
        mode = self.effective_valhalla_mode()
        opts = options if isinstance(options, dict) else {}
        injected = self._injected_transport(opts)
        if mode == "remote":
            return bool(self.remote_valhalla_url())
        if mode == "local":
            return bool(
                self.valhalla.ready
                or os.environ.get("WHEREABOUTS_MATCHING_MODULE")
                or injected
            )
        explicit_off = (
            self.user_settings.valhalla_mode == "off"
            or self.options.valhalla_mode == "off"
            or opts.get("valhalla_mode") == "off"
        )
        return bool(injected and not explicit_off)

    def match_options(self) -> dict[str, Any]:
        return self.options_for(None)

    def options_for(self, device_id: int | None = None) -> dict[str, Any]:
        opts = dict(self.MATCH_DEFAULTS)
        opts.update(self.effective_options())
        opts["device_id"] = device_id
        user = self.user_settings
        if self.effective_valhalla_mode() == "remote":
            opts["valhalla_url"] = self.remote_valhalla_url()
            opts["valhalla_api_key"] = user.remote_valhalla_api_key
            opts["valhalla_api_key_mode"] = user.remote_api_key_mode
        else:
            if not str(opts.get("valhalla_url") or "").strip():
                opts["valhalla_url"] = f"http://127.0.0.1:{self.valhalla.listen_port}"
            # A remote key must never be sent to the local service.
            opts["valhalla_api_key"] = ""
            opts["valhalla_api_key_mode"] = user.remote_api_key_mode
        return opts

    def zones_option(self) -> list[dict[str, Any]]:
        """Places in the shape the matcher expects for origin/destination labelling."""
        return [
            {
                "name": z.get("name"),
                "lat": z.get("lat"),
                "lon": z.get("lon"),
                "radius_m": z.get("radius_m") or 100.0,
            }
            for z in self.zones
            if z.get("name") and z.get("lat") is not None and z.get("lon") is not None
        ]

    # ------------------------------------------------------------------ map config
    def default_map_center(self) -> dict[str, Any]:
        user = self.user_settings
        region_id = (
            user.selected_region_id
            or user.installed_valhalla_region
            or user.installed_pmtiles_region
        )
        if region_id and region_id != "custom":
            region = rc.get_region(region_id)
            if region is not None:
                try:
                    return rc.bbox_center_and_zoom(region["bbox"])
                except (ValueError, KeyError, TypeError):
                    pass
        return dict(DEFAULT_MAP_CENTER)

    async def suggested_regions(self, limit: int = 6) -> list[dict[str, Any]]:
        """Regions around the newest known device position, else the curated seeds."""
        point: tuple[float, float] | None = None
        try:
            async with self.session_factory() as session:
                devices = await list_devices(session)
            for device in reversed(devices):
                if device.last_lat is not None and device.last_lon is not None:
                    point = (float(device.last_lat), float(device.last_lon))
                    break
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("suggested regions device lookup failed: %s", exc)
        items = (
            rc.suggest_regions_for_point(point[0], point[1])
            if point is not None
            else rc.seed_popular_regions()
        )
        return [
            {
                "id": item["id"],
                "name": item.get("name") or item["id"],
                "continent": item.get("continent"),
            }
            for item in items[:limit]
        ]

    async def pending_rematch_count(self) -> int:
        try:
            async with self.session_factory() as session:
                result = await session.execute(
                    select(func.count())
                    .select_from(Trip)
                    .where(Trip.status.in_(PENDING_REMATCH_STATUSES))
                )
                return int(result.scalar_one() or 0)
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("pending rematch count failed: %s", exc)
            return 0

    async def map_config_summary(self) -> dict[str, Any]:
        user = self.user_settings
        return {
            "map_mode": self.effective_map_mode(),
            "online_style_url": user.online_style_url,
            "pmtiles_available": self.pmtiles_available(),
            "pmtiles_version": int(user.pmtiles_version or 1),
            "valhalla_mode": self.effective_valhalla_mode(),
            "valhalla_ready": bool(self.valhalla.ready),
            "valhalla_state": self.valhalla.state,
            "remote_live_matching": bool(
                user.remote_live_matching and self.remote_valhalla_url()
            ),
            "selected_region_id": user.selected_region_id,
            "installed_valhalla_region": user.installed_valhalla_region,
            "installed_pmtiles_region": user.installed_pmtiles_region,
            "pending_rematch_count": await self.pending_rematch_count(),
            "active_job": self.maps.active_job_dict(),
            "default_center": self.default_map_center(),
        }

    async def map_config_full(self) -> dict[str, Any]:
        user = self.user_settings
        status = self.valhalla.status_dict()
        # The overview should not need the hosted download catalog for display names.
        installed_names = {}
        for region_id in (user.installed_pmtiles_region, user.installed_valhalla_region):
            if region_id and (region := rc.get_region(region_id)):
                installed_names[region_id] = region["name"]
        pmtiles_path = self.effective_pmtiles_path()
        pmtiles_bytes: int | None = None
        if pmtiles_path is not None:
            try:
                pmtiles_bytes = pmtiles_path.stat().st_size
            except OSError:
                pmtiles_bytes = None
        return {
            "settings": user.public_dict(),
            "installed_region_names": installed_names,
            "effective_map_mode": self.effective_map_mode(),
            "effective_valhalla_mode": self.effective_valhalla_mode(),
            "valhalla_status": status,
            "host_capabilities": self.maps.capabilities(),
            "pmtiles_available": pmtiles_path is not None,
            "pmtiles_bytes": pmtiles_bytes,
            "valhalla_tiles_bytes": status.get("tiles_bytes"),
            "pending_rematch_count": await self.pending_rematch_count(),
            "suggested_regions": await self.suggested_regions(),
            "catalog_configured": bool(self.options.catalog_url),
            "worker_configured": bool(self.options.worker_url),
            "active_job": self.maps.active_job_dict(),
            "default_center": self.default_map_center(),
        }

    # ------------------------------------------------------------------ device state
    def state_for(self, device) -> DeviceState:
        ds = self.device_states.get(device.id)
        if ds is None:
            ds = DeviceState(device_id=device.id, state=device.state or PARKED)
            ds.active_trip_id = device.active_trip_id
            if device.state in (PARKED, None) and device.last_lat is not None and device.last_lon is not None:
                ds.park_anchor_lat = device.last_lat
                ds.park_anchor_lon = device.last_lon
            if device.last_road_name:
                # After a restart the stored name is only trusted near the last snapped
                # position; it is still looked up again because road_checked is False.
                ds.road_lat, ds.road_lon = device.last_snapped_lat, device.last_snapped_lon
            self.device_states[device.id] = ds
        return ds

    def reset_state(self, device_id: int, *, state: str = PARKED) -> DeviceState:
        ds = DeviceState(device_id=device_id, state=state)
        self.device_states[device_id] = ds
        return ds

    # ------------------------------------------------------------------ snapshots
    async def build_snapshot(self) -> dict[str, Any]:
        async with self.session_factory() as session:
            devices = await list_devices(session)
            places = await list_places(session)
            return {
                "devices": await live_devices(session, devices),
                "places": [place_dict(p) for p in places],
                "units": self.effective_units(),
                "map_config": await self.map_config_summary(),
            }

    async def broadcast(self) -> None:
        if not self.broadcaster.clients:
            return
        try:
            snapshot = await self.build_snapshot()
        except Exception as exc:  # pragma: no cover
            log.warning("snapshot build failed: %s", exc)
            return
        await self.broadcaster.broadcast_snapshot(snapshot)

    async def publish_live(self, device_id: int) -> None:
        """Publish a device's current row to HA.

        Reads it under the lock, so overlapping ingests and road lookups can never leave
        an older snapshot as the retained state.
        """
        async with self._publish_lock:
            async with self.session_factory() as session:
                device = await get_device(session, device_id)
                data = await live_devices(session, [device]) if device is not None else []
            if data:
                await self.ha.publish_device(data[0])

    # ------------------------------------------------------------------ zones
    async def sync_zones(self) -> list[dict[str, Any]]:
        """Refresh zones from HA; keep the previous set if HA is unavailable."""
        from .store import list_places, sync_places

        zones = await self.ha.fetch_zones()
        if zones is None:
            # HA unreachable: keep whatever places we already have rather than deleting.
            try:
                async with self.session_factory() as session:
                    self.zones = [place_dict(p) for p in await list_places(session)]
            except Exception as exc:  # pragma: no cover
                log.warning("zone fallback read failed: %s", exc)
            return self.zones
        try:
            async with self.session_factory() as session:
                await sync_places(session, zones)
        except Exception as exc:  # pragma: no cover
            # SQL errors may include private zone attributes in the parameters.
            log.warning("zone sync persist failed: %s", type(exc).__name__)
            return self.zones
        # Connected clients stop polling. Notify them only after the new places
        # are committed so their snapshot agrees with /api/live.
        if self.zones != zones:
            self.zones = zones
            await self.broadcast()
        return zones

    async def start_zone_sync(self) -> None:
        await self.sync_zones()

        async def _loop() -> None:
            while True:
                await asyncio.sleep(ZONE_SYNC_INTERVAL_S)
                await self.sync_zones()

        self._zone_task = asyncio.create_task(_loop(), name="whereabouts-zone-sync")

    async def start_valhalla(self) -> None:
        """Bring up the embedded Valhalla service when it is the effective source."""
        if self.effective_valhalla_mode() == "remote":
            return
        if self.user_settings.valhalla_mode == "off" or (
            self.user_settings.valhalla_mode is None and self.options.valhalla_mode == "off"
        ):
            self.valhalla.state = "disabled"
            self.valhalla.ready = False
            return
        await self.valhalla.start()

    async def close(self) -> None:
        if self._zone_task is not None:
            self._zone_task.cancel()
            try:
                await self._zone_task
            except (asyncio.CancelledError, Exception):
                pass
        road_tasks = list(self.road_tasks.values())
        for task in road_tasks:
            task.cancel()
        await asyncio.gather(*road_tasks, return_exceptions=True)
        try:
            await self.maps.close()
        except Exception:  # pragma: no cover
            pass
        try:
            await self.valhalla.stop()
        except Exception:  # pragma: no cover
            pass
        await self.engine.dispose()
