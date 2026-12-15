"""Region installation, PMTiles extraction and manual Valhalla uploads.

Whereabouts ships with Great Britain, but the UI lets a household download (or
build) any region from the worldwide Geofabrik catalogue.  This module owns the
one-at-a-time background job that performs that work:

* **hosted** – a pre-built ``<region>.tar.zst`` published by CI, downloaded in
  parts, SHA-256 verified, decompressed and installed atomically;
* **cloud_build** – asks the Cloudflare relay Worker to build the region (only
  the region id leaves the device), polls until it is ready, then downloads it;
* **local_build** – downloads the Geofabrik ``.pbf`` and runs
  ``valhalla_build_tiles`` / ``valhalla_build_extract`` on this host.

It also extracts a regional Protomaps PMTiles archive with the ``pmtiles`` CLI
and accepts a manually uploaded ``valhalla_tiles.tar`` / ``.tar.zst``.

Nothing here ever reads or transmits GPS data.  Every failure is surfaced
through the job's ``error``/``status`` fields (and a typed exception when the
request itself cannot start), so the UI can explain what went wrong.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Mapping

import httpx

from . import regions_catalog as rc

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .runtime import Runtime

log = logging.getLogger("whereabouts.maps")

MIN_TAR_BYTES = 1024 * 1024
PMTILES_MIN_BYTES = 1024
HOSTED_PART_RETRIES = 3
CATALOG_TTL_S = 300
CLOUD_POLL_INTERVAL_S = 10
CLOUD_TIMEOUT_S = 45 * 60
JOB_TRAIL_LIMIT = 250

CLOUD_ETA_TEXT = (
    "Usually 5–15 minutes — you can close this panel and trips will keep recording."
)


class JobConflictError(RuntimeError):
    """Another map job is already running."""


class CloudConfirmationRequiredError(RuntimeError):
    """A cloud build was requested without the user's explicit consent."""


class PreFlightError(RuntimeError):
    """The requested operation cannot start on this host as configured."""


class _CatalogMismatchError(PreFlightError):
    """The downloaded part disagrees with the catalogued size or hash."""


def _now_ts() -> int:
    return int(time.time())


def _slug(region_id: str) -> str:
    return region_id.replace("/", "--")


class MapManager:
    """Owns the single active map job and all map artefact installation."""

    def __init__(self, runtime: "Runtime") -> None:
        self.rt = runtime
        self._job: dict[str, Any] | None = None
        self._task: asyncio.Task[None] | None = None
        self._proc: Any = None
        self._closed = False
        self._catalog_cache: tuple[float, dict[str, dict[str, Any]], set[str]] | None = None
        self._cloud_status: dict[str, str] = {}
        # Tests can inject a transport (or set this) instead of touching the network.
        self.http_transport: Any = None
        self.cloud_poll_interval_s = CLOUD_POLL_INTERVAL_S
        self.pmtiles_source_url: str | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def maps_dir(self) -> Path:
        return Path(self.rt.settings.maps_dir)

    @property
    def tmp_root(self) -> Path:
        return self.maps_dir / ".tmp"

    def _transport(self) -> Any:
        return self.http_transport if self.http_transport is not None else getattr(
            self.rt, "http_transport", None
        )

    def _client(self, timeout: float = 60.0, transport: Any = None) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        chosen = transport if transport is not None else self._transport()
        if chosen is not None:
            kwargs["transport"] = chosen
        return httpx.AsyncClient(**kwargs)

    # ------------------------------------------------------------------- jobs
    def job_dict(self) -> dict[str, Any] | None:
        return dict(self._job) if self._job is not None else None

    def active_job_dict(self) -> dict[str, Any] | None:
        job = self._job
        if job is None or job.get("status") != "running":
            return None
        return dict(job)

    def _ensure_idle(self) -> None:
        if self._job is not None and self._job.get("status") == "running":
            raise JobConflictError("a map job is already running")

    def _new_job(self, kind: str, region_id: str | None) -> dict[str, Any]:
        now = _now_ts()
        self._job = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "region_id": region_id,
            "stage": "queued",
            "message": "Queued",
            "eta_text": "",
            "progress_pct": 0.0,
            "bytes_done": 0,
            "bytes_total": 0,
            "status": "running",
            "error": None,
            "started_at": now,
            "updated_at": now,
        }
        return self._job

    def _update(
        self,
        *,
        stage: str | None = None,
        message: str | None = None,
        eta_text: str | None = None,
        progress_pct: float | None | object = ...,
        bytes_done: int | None = None,
        bytes_total: int | None = None,
    ) -> None:
        job = self._job
        if job is None:
            return
        if stage is not None:
            job["stage"] = stage
        if message is not None:
            job["message"] = message
        if eta_text is not None:
            job["eta_text"] = eta_text
        if progress_pct is not ...:
            job["progress_pct"] = progress_pct
        if bytes_done is not None:
            job["bytes_done"] = int(bytes_done)
        if bytes_total is not None:
            job["bytes_total"] = int(bytes_total)
        job["updated_at"] = _now_ts()

    def _set_progress(self, done: int, total: int) -> None:
        job = self._job
        if job is None:
            return
        job["bytes_done"] = int(done)
        if total > 0:
            job["bytes_total"] = int(total)
            job["progress_pct"] = round(min(100.0, (done / total) * 100.0), 1)
        job["updated_at"] = _now_ts()

    def _complete(self, message: str = "Map updated") -> None:
        self._update(stage="completed", message=message, progress_pct=100.0)
        if self._job is not None:
            self._job["status"] = "completed"
            self._job["eta_text"] = ""

    def _fail(self, message: str) -> None:
        self._update(stage="failed", message=message)
        if self._job is not None:
            self._job["status"] = "failed"
            self._job["error"] = message
            self._job["eta_text"] = ""

    def _cancel(self, message: str = "Cancelled") -> None:
        self._update(stage="cancelled", message=message)
        if self._job is not None:
            self._job["status"] = "cancelled"
            self._job["error"] = None
            self._job["eta_text"] = ""

    async def wait_for_job(self) -> None:
        """Await the running job (used by tests and shutdown)."""
        task = self._task
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _broadcast_safe(self) -> None:
        try:
            await self.rt.broadcast()
        except Exception:  # pragma: no cover - defensive
            pass

    async def cancel_job(self) -> dict[str, Any]:
        job = self._job
        if job is None or job.get("status") != "running":
            return {"cancelled": False, "job": self.job_dict()}
        task = self._task
        self._cancel("The map job was cancelled.")
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:  # pragma: no cover - process may already be gone
                pass
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        await self._broadcast_safe()
        return {"cancelled": True, "job": self.job_dict()}

    # --------------------------------------------------------------- capabilities
    def capabilities(self) -> dict[str, Any]:
        total_ram = available_ram = None
        try:
            info = None
            if sys.platform.startswith("linux"):
                info = Path("/proc/meminfo").read_text(encoding="utf-8")
            if info:
                values: dict[str, int] = {}
                for line in info.splitlines():
                    key, _, rest = line.partition(":")
                    parts = rest.strip().split()
                    if parts and parts[0].isdigit():
                        values[key.strip()] = int(parts[0]) * 1024
                if values.get("MemTotal"):
                    total_ram = round(values["MemTotal"] / 1024 ** 3, 1)
                if values.get("MemAvailable"):
                    available_ram = round(values["MemAvailable"] / 1024 ** 3, 1)
        except OSError:
            pass
        free_disk = 0.0
        try:
            target = self.maps_dir
            target.mkdir(parents=True, exist_ok=True)
            free_disk = round(shutil.disk_usage(str(target)).free / 1024 ** 3, 1)
        except OSError:
            free_disk = 0.0
        return {
            "total_ram_gb": total_ram,
            "available_ram_gb": available_ram,
            "free_disk_gb": free_disk,
            "has_valhalla_builder": shutil.which("valhalla_build_tiles") is not None,
            "has_pmtiles_cli": shutil.which("pmtiles") is not None,
            "has_zstd": shutil.which("zstd") is not None or _zstd_available(),
        }

    def can_build_locally(self, region: Mapping[str, Any]) -> tuple[bool, str | None]:
        caps = self.capabilities()
        if not caps["has_valhalla_builder"]:
            return False, "valhalla_build_tiles is not installed on this device"
        if shutil.which("valhalla_build_extract") is None:
            return False, "valhalla_build_extract is not installed on this device"
        if not region.get("pbf_url"):
            return False, "this region has no known Geofabrik download"
        try:
            needed = float(region.get("est_pbf_mb") or 0) * 3.0 / 1024.0
        except (TypeError, ValueError):
            needed = 0.0
        if caps["free_disk_gb"] < needed:
            return False, (
                f"needs about {needed:.1f} GB of free disk, "
                f"only {caps['free_disk_gb']:.1f} GB available"
            )
        try:
            est_ram = float(region.get("est_ram_gb") or 0)
        except (TypeError, ValueError):
            est_ram = 0.0
        if est_ram > 0:
            if caps["total_ram_gb"] is not None and caps["total_ram_gb"] < est_ram:
                return False, (
                    f"local build needs about {est_ram:.1f} GB RAM, "
                    f"this device has {caps['total_ram_gb']:.1f} GB"
                )
            if caps["available_ram_gb"] is not None and caps["available_ram_gb"] < est_ram:
                return False, (
                    f"local build needs about {est_ram:.1f} GB free RAM, "
                    f"only {caps['available_ram_gb']:.1f} GB available"
                )
        return True, None

    # ---------------------------------------------------------------- catalogue
    def _worker_url(self) -> str:
        return str(self.rt.settings.options.worker_url or "").rstrip("/")

    def _catalog_url(self) -> str:
        explicit = str(self.rt.settings.options.catalog_url or "").strip()
        if explicit:
            return explicit
        worker = self._worker_url()
        return f"{worker}/catalog" if worker else ""

    @staticmethod
    def _normalise_catalog(data: Any) -> tuple[dict[str, dict[str, Any]], set[str]]:
        regions: dict[str, dict[str, Any]] = {}
        in_progress: set[str] = set()
        raw: Any = data
        if isinstance(data, Mapping):
            if isinstance(data.get("in_progress_regions"), list):
                in_progress = {str(item) for item in data["in_progress_regions"]}
            for key in ("regions", "data"):
                if isinstance(data.get(key), (dict, list)):
                    raw = data[key]
                    break
        if isinstance(raw, Mapping):
            for region_id, value in raw.items():
                entry = dict(value) if isinstance(value, Mapping) else {}
                entry.setdefault("id", str(region_id))
                regions[str(region_id)] = entry
        elif isinstance(raw, list):
            for value in raw:
                if not isinstance(value, Mapping) or "id" not in value:
                    continue
                entry = dict(value)
                regions[str(entry.pop("id"))] = entry
        return regions, in_progress

    async def _fetch_catalog(self) -> tuple[dict[str, dict[str, Any]], set[str], str | None]:
        url = self._catalog_url()
        if not url:
            return {}, set(), None
        try:
            async with self._client(timeout=20.0) as client:
                response = await client.get(url)
            if response.status_code != 200:
                raise PreFlightError(f"catalogue returned HTTP {response.status_code}")
            data = response.json()
        except Exception as exc:  # network/parse errors are not fatal
            message = f"could not load the region catalogue: {exc}"
            if self._catalog_cache is not None:
                cached, progress = self._catalog_cache[1], self._catalog_cache[2]
                return cached, progress, message
            return {}, set(), message
        regions, in_progress = self._normalise_catalog(data)
        if isinstance(data, Mapping) and "in_progress_regions" in data:
            for region_id, status in list(self._cloud_status.items()):
                if status == "building" and region_id not in in_progress:
                    self._cloud_status.pop(region_id, None)
        for region_id in in_progress:
            self._cloud_status.setdefault(region_id, "building")
        for region_id in regions:
            if self._cloud_status.get(region_id) in ("building", "queued"):
                self._cloud_status.pop(region_id, None)
        return regions, in_progress, None

    async def catalog(self) -> tuple[dict[str, dict[str, Any]], str | None]:
        """Return ``(regions, error)``; successful lookups are cached briefly."""
        now = time.monotonic()
        if self._catalog_cache is not None and now - self._catalog_cache[0] < CATALOG_TTL_S:
            return self._catalog_cache[1], None
        regions, in_progress, error = await self._fetch_catalog()
        if error is None:
            self._catalog_cache = (now, regions, in_progress)
        return regions, error

    async def _hosted_entry(self, region_id: str, *, refresh: bool = False) -> dict[str, Any] | None:
        if refresh:
            self._catalog_cache = None
        regions, _ = await self.catalog()
        entry = regions.get(region_id)
        if not entry:
            return None
        parts = entry.get("parts")
        has_parts = isinstance(parts, list) and any(
            isinstance(part, Mapping) and part.get("url") for part in parts
        )
        if has_parts or entry.get("url") or entry.get("download_url"):
            return entry
        return None

    @staticmethod
    def _entry_parts(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
        parts = entry.get("parts")
        if isinstance(parts, list):
            return [dict(part) for part in parts if isinstance(part, Mapping) and part.get("url")]
        url = entry.get("download_url") or entry.get("url")
        if url:
            return [
                {
                    "url": str(url),
                    "bytes": entry.get("compressed_bytes") or entry.get("bytes"),
                    "sha256": entry.get("sha256"),
                }
            ]
        return []

    @staticmethod
    def _entry_bytes(entry: Mapping[str, Any], parts: list[dict[str, Any]]) -> int | None:
        for key in ("compressed_bytes", "bytes", "size_bytes"):
            value = entry.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return int(value)
        total = 0
        for part in parts:
            value = part.get("bytes")
            if isinstance(value, (int, float)) and value > 0:
                total += int(value)
        return total or None

    # ------------------------------------------------------------------ regions
    async def regions_payload(self) -> dict[str, Any]:
        catalog, error = await self.catalog()
        user = self.rt.user_settings
        suggested = await self.rt.suggested_regions()
        suggested_ids = [item["id"] for item in suggested]
        items: list[dict[str, Any]] = []
        for base in rc.all_regions():
            region_id = base["id"]
            entry = catalog.get(region_id) or {}
            parts = self._entry_parts(entry) if entry else []
            hosted = bool(parts)
            can_build, reason = self.can_build_locally(base)
            cloud_status = self._cloud_status.get(region_id)
            if hosted:
                cloud_status = "ready"
            elif cloud_status not in ("ready", "building", "queued"):
                cloud_status = None
            items.append(
                {
                    "id": region_id,
                    "name": base.get("name") or region_id,
                    "continent": base.get("continent"),
                    "parent": base.get("parent"),
                    "bbox": list(base.get("bbox") or []),
                    "est_pbf_mb": base.get("est_pbf_mb"),
                    "est_ram_gb": base.get("est_ram_gb"),
                    "seed_popular": bool(base.get("seed_popular")),
                    "hosted": hosted,
                    "hosted_bytes": self._entry_bytes(entry, parts) if hosted else None,
                    "built_at": entry.get("built_at") or entry.get("updated_at"),
                    "cloud_status": cloud_status,
                    "can_build_locally": can_build,
                    "local_build_reason": reason,
                    "installed_valhalla": user.installed_valhalla_region == region_id,
                    "installed_pmtiles": user.installed_pmtiles_region == region_id,
                }
            )
        return {
            "regions": items,
            "suggested_region_ids": suggested_ids,
            "catalog_error": error,
        }

    # ------------------------------------------------------------------ install
    async def install_region(
        self,
        region_id: str,
        source: str = "auto",
        also_extract_pmtiles: bool = False,
        confirm_cloud_request: bool = False,
    ) -> dict[str, Any]:
        self._ensure_idle()
        if source not in ("auto", "hosted", "cloud_build", "local_build"):
            raise ValueError(f"unknown install source: {source}")
        region = rc.get_region(region_id)
        if region is None:
            raise PreFlightError(f"unknown region: {region_id}")

        entry = await self._hosted_entry(region_id)
        resolved = source
        if source == "auto":
            if entry is not None:
                resolved = "hosted"
            elif self._worker_url():
                resolved = "cloud_build"
            elif self.can_build_locally(region)[0]:
                resolved = "local_build"
            else:
                raise PreFlightError(
                    "this region is not pre-built, cloud builds are not configured, "
                    "and it cannot be built on this device"
                )

        if resolved == "hosted" and entry is None:
            raise PreFlightError("this region has no pre-built routing archive yet")
        if resolved == "cloud_build":
            if not self._worker_url():
                raise PreFlightError("cloud builds are not configured on this server")
            if not confirm_cloud_request:
                raise CloudConfirmationRequiredError(
                    "Requesting a cloud build sends the region id to the build service. "
                    "Confirm to continue."
                )
            self._cloud_status[region_id] = "queued"
        if resolved == "local_build":
            ok, reason = self.can_build_locally(region)
            if not ok:
                raise PreFlightError(reason or "local build is not available")

        job = self._new_job("install_region", region_id)
        self._task = asyncio.create_task(
            self._run_install(job, region, resolved, entry, also_extract_pmtiles),
            name=f"map-install-{region_id}",
        )
        await self._broadcast_safe()
        return {"job": self.job_dict()}

    async def _run_install(
        self,
        job: dict[str, Any],
        region: dict[str, Any],
        resolved: str,
        entry: dict[str, Any] | None,
        also_extract_pmtiles: bool,
    ) -> None:
        try:
            if resolved == "hosted":
                await self._install_hosted(job, region, entry or {}, also_extract_pmtiles)
            elif resolved == "cloud_build":
                await self._install_cloud(job, region, also_extract_pmtiles)
            else:
                await self._install_local(job, region, also_extract_pmtiles)
            if self._job is job and job["status"] == "running":
                self._complete("Map updated")
        except asyncio.CancelledError:
            if self._job is job and job["status"] == "running":
                self._cancel("The map job was cancelled.")
            raise
        except (PreFlightError, JobConflictError, ValueError) as exc:
            if self._job is job:
                self._fail(str(exc))
        except Exception as exc:  # pragma: no cover - unexpected
            log.exception("map job failed: %s", exc)
            if self._job is job:
                self._fail(str(exc) or exc.__class__.__name__)
        finally:
            self._cleanup_tmp(job["id"])
            await self._broadcast_safe()

    def _tmp_dir(self, job_id: str) -> Path:
        path = self.tmp_root / job_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _cleanup_tmp(self, job_id: str) -> None:
        path = self.tmp_root / job_id
        shutil.rmtree(path, ignore_errors=True)
        try:
            if not any(self.tmp_root.iterdir()):
                self.tmp_root.rmdir()
        except OSError:
            pass

    # ------------------------------------------------------------------ hosted
    async def _install_hosted(
        self,
        job: dict[str, Any],
        region: dict[str, Any],
        entry: Mapping[str, Any],
        also_extract_pmtiles: bool,
    ) -> None:
        parts = self._entry_parts(entry)
        if not parts:
            raise PreFlightError("this region has no downloadable archive")
        total = self._entry_bytes(entry, parts) or 0
        tmp = self._tmp_dir(job["id"])
        archive = tmp / f"{_slug(region['id'])}.tar.zst"
        self._update(
            stage="downloading",
            message=f"Downloading routing tiles for {region.get('name') or region['id']}",
            eta_text="",
            progress_pct=0.0,
            bytes_total=total,
        )
        for catalog_attempt in range(2):
            downloaded = 0
            try:
                with archive.open("wb") as combined:
                    for index, part in enumerate(parts):
                        part_path = tmp / f"part{index:02d}"
                        await self._download_part(
                            str(part["url"]),
                            part_path,
                            part,
                            index,
                            len(parts),
                            downloaded,
                            total,
                        )
                        with part_path.open("rb") as handle:
                            shutil.copyfileobj(handle, combined, length=1024 * 1024)
                        downloaded += part_path.stat().st_size
                        part_path.unlink(missing_ok=True)
                        self._set_progress(downloaded, total)
                if total and downloaded != total:
                    raise PreFlightError(
                        f"archive size mismatch: expected {total} bytes, got {downloaded}"
                    )
                break
            except _CatalogMismatchError as exc:
                if catalog_attempt == 0:
                    refreshed = await self._hosted_entry(region["id"], refresh=True)
                    if refreshed is not None and self._entry_parts(refreshed) != parts:
                        entry = refreshed
                        parts = self._entry_parts(entry)
                        total = self._entry_bytes(entry, parts) or 0
                        self._update(
                            bytes_total=total,
                            bytes_done=0,
                            progress_pct=0.0,
                        )
                        archive.unlink(missing_ok=True)
                        continue
                raise PreFlightError(str(exc)) from exc
        self._update(
            stage="extracting",
            message="Extracting routing tiles",
            progress_pct=None,
        )
        tar_path = await self._decompress_if_needed(archive, tmp)
        if tar_path != archive:
            archive.unlink(missing_ok=True)
        ok, reason = self.rt.valhalla.validate_tiles_tar(tar_path)
        if not ok:
            raise PreFlightError(f"downloaded archive is not usable: {reason}")
        await self._install_tar(tar_path, region["id"])
        if also_extract_pmtiles:
            await self._extract_pmtiles_for(job, region, inner=True)

    async def _download_part(
        self,
        url: str,
        dest: Path,
        part: Mapping[str, Any],
        index: int,
        count: int,
        already: int,
        total: int,
    ) -> None:
        expected = part.get("bytes")
        expected = int(expected) if isinstance(expected, (int, float)) else None
        sha = str(part.get("sha256") or "").lower() or None
        last_error: Exception | None = None
        for attempt in range(1, HOSTED_PART_RETRIES + 1):
            written = 0
            digest = hashlib.sha256()
            try:
                async with self._client(timeout=180.0) as client:
                    async with client.stream(
                        "GET", url, headers={"Accept-Encoding": "identity"}
                    ) as response:
                        if response.status_code != 200:
                            raise PreFlightError(
                                f"download failed with HTTP {response.status_code}"
                            )
                        raw_cl = response.headers.get("content-length")
                        content_length: int | None = None
                        if raw_cl is not None:
                            stripped = raw_cl.strip()
                            if stripped.isdigit():
                                content_length = int(stripped)
                        if (
                            expected is not None
                            and content_length is not None
                            and content_length != expected
                        ):
                            raise _CatalogMismatchError(
                                f"part {index + 1}/{count} size mismatch: "
                                f"expected {expected}, got {content_length}"
                            )
                        with dest.open("wb") as handle:
                            async for chunk in response.aiter_bytes(1024 * 256):
                                if not chunk:
                                    continue
                                handle.write(chunk)
                                digest.update(chunk)
                                written += len(chunk)
                                self._set_progress(already + written, total)
                if expected is not None and written != expected:
                    msg = (
                        f"part {index + 1}/{count} size mismatch: "
                        f"expected {expected}, got {written}"
                    )
                    if content_length is not None and written == content_length:
                        raise _CatalogMismatchError(msg)
                    raise PreFlightError(msg)
                if sha and digest.hexdigest() != sha:
                    msg = f"part {index + 1}/{count} failed its SHA-256 check"
                    if content_length is None or written == content_length:
                        raise _CatalogMismatchError(msg)
                    raise PreFlightError(msg)
                return
            except _CatalogMismatchError:
                dest.unlink(missing_ok=True)
                raise
            except (PreFlightError, httpx.HTTPError, OSError) as exc:
                last_error = exc
                dest.unlink(missing_ok=True)
                if attempt >= HOSTED_PART_RETRIES:
                    break
                await asyncio.sleep(0.5 * attempt)
        raise PreFlightError(
            f"could not download part {index + 1}/{count}: {last_error}"
        )

    async def _decompress_if_needed(self, archive: Path, tmp: Path) -> Path:
        with archive.open("rb") as handle:
            magic = handle.read(4)
        if magic[:4] != b"\x28\xb5\x2f\xfd":
            return archive
        output = tmp / "valhalla_tiles.tar.new"
        try:
            await asyncio.to_thread(_zstd_decompress_file, archive, output)
        except Exception as exc:
            raise PreFlightError(f"could not decompress the tile archive: {exc}") from exc
        return output

    async def _install_tar(self, tar_path: Path, region_id: str) -> None:
        self._update(
            stage="installing",
            message="Installing routing tiles",
            progress_pct=None,
        )
        self.maps_dir.mkdir(parents=True, exist_ok=True)
        target = self.maps_dir / "valhalla_tiles.tar"
        await self.rt.valhalla.stop()
        os.replace(tar_path, target)
        settings = self.rt.user_settings
        settings.valhalla_mode = "local"
        if region_id != "custom":
            settings.selected_region_id = region_id
        settings.installed_valhalla_region = region_id
        self.rt.save_user_settings()
        self._update(
            stage="starting_valhalla",
            message="Starting Valhalla",
            progress_pct=None,
        )
        await self.rt.valhalla.reload()

    # ------------------------------------------------------------------- cloud
    async def _install_cloud(
        self, job: dict[str, Any], region: dict[str, Any], also_extract_pmtiles: bool
    ) -> None:
        worker = self._worker_url()
        region_id = region["id"]
        self._update(
            stage="cloud_build",
            message=f"Requesting a cloud build for {region.get('name') or region_id}",
            eta_text=CLOUD_ETA_TEXT,
            progress_pct=None,
        )
        self._cloud_status[region_id] = "queued"
        async with self._client(timeout=30.0) as client:
            response = await client.post(f"{worker}/request", json={"region_id": region_id})
            if response.status_code not in (200, 202):
                raise PreFlightError(
                    f"the cloud builder rejected the request (HTTP {response.status_code})"
                )
            try:
                body = response.json()
            except ValueError:
                body = {}
        status = str(body.get("status") or "queued")
        ready_entry: dict[str, Any] | None = None
        if status == "ready":
            self._cloud_status[region_id] = "ready"
            raw_region = body.get("region")
            if isinstance(raw_region, Mapping) and self._entry_parts(raw_region):
                ready_entry = dict(raw_region)
        else:
            self._cloud_status[region_id] = "building" if status == "building" else "queued"
            self._update(
                stage="waiting_cloud",
                message="Waiting for the cloud build to finish",
                eta_text=CLOUD_ETA_TEXT,
                progress_pct=None,
            )
            status, ready_entry = await self._poll_cloud(region_id)

        if status != "ready":
            raise PreFlightError(f"the cloud build did not finish (status: {status})")
        self._cloud_status[region_id] = "ready"
        entry = (
            ready_entry
            if ready_entry and self._entry_parts(ready_entry)
            else await self._hosted_entry(region_id, refresh=True)
        )
        if entry is None:
            raise PreFlightError("the cloud build finished but no archive was published")
        await self._install_hosted(job, region, entry, also_extract_pmtiles)

    async def _poll_cloud(self, region_id: str) -> tuple[str, dict[str, Any] | None]:
        worker = self._worker_url()
        deadline = time.monotonic() + CLOUD_TIMEOUT_S
        status_url = f"{worker}/status/{_urlquote(region_id)}"
        seen_active = False
        missing_streak = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(max(0.0, self.cloud_poll_interval_s))
            try:
                async with self._client(timeout=30.0) as client:
                    response = await client.get(status_url)
                if response.status_code == 200:
                    data = response.json()
                    status = str(data.get("status") or "queued")
                    if status == "ready":
                        raw_region = data.get("region")
                        entry = (
                            dict(raw_region)
                            if isinstance(raw_region, Mapping) and self._entry_parts(raw_region)
                            else None
                        )
                        return "ready", entry
                    if status == "failed":
                        return "failed", None
                    if status in ("queued", "building"):
                        seen_active = True
                        missing_streak = 0
                        self._cloud_status[region_id] = (
                            "building" if status == "building" else "queued"
                        )
                    elif status == "not_built" and seen_active:
                        missing_streak += 1
                        if missing_streak >= 6:
                            return "failed", None
            except Exception as exc:  # transient; keep polling until the deadline
                log.debug("cloud status poll failed: %s", exc)
        raise PreFlightError("timed out waiting for the cloud build")

    # ------------------------------------------------------------- local build
    async def _install_local(
        self, job: dict[str, Any], region: dict[str, Any], also_extract_pmtiles: bool
    ) -> None:
        pbf_url = str(region.get("pbf_url") or "")
        if not pbf_url:
            raise PreFlightError("this region has no Geofabrik extract")
        tmp = self._tmp_dir(job["id"])
        pbf = tmp / f"{_slug(region['id'])}.pbf"
        self._update(
            stage="downloading",
            message=f"Downloading OpenStreetMap data for {region.get('name') or region['id']}",
            progress_pct=0.0,
        )
        await self._download_plain(pbf_url, pbf)
        md5 = await self._fetch_md5(pbf_url)
        if md5 is not None and _md5_file(pbf) != md5:
            raise PreFlightError("the downloaded OpenStreetMap extract failed its MD5 check")

        tiles_dir = tmp / "tiles"
        tiles_dir.mkdir(parents=True, exist_ok=True)
        tar_path = tmp / "valhalla_tiles.tar"
        config_path = tmp / "valhalla-build.json"
        await asyncio.to_thread(
            _write_local_build_config, tiles_dir, tar_path, config_path
        )
        self._update(
            stage="extracting",
            message="Building routing tiles on this device",
            progress_pct=None,
        )
        await self._run_build(
            ["valhalla_build_tiles", "-c", str(config_path), str(pbf)], job
        )
        await self._run_build(
            ["valhalla_build_extract", "-c", str(config_path), "-v"], job
        )
        if not tar_path.is_file():
            raise PreFlightError("valhalla_build_extract produced no tile archive")
        ok, reason = self.rt.valhalla.validate_tiles_tar(tar_path)
        if not ok:
            raise PreFlightError(f"built archive is not usable: {reason}")
        await self._install_tar(tar_path, region["id"])
        pbf.unlink(missing_ok=True)
        if also_extract_pmtiles:
            await self._extract_pmtiles_for(job, region, inner=True)

    async def _download_plain(self, url: str, dest: Path) -> None:
        """Download a whole file (Geofabrik PBF) with progress when available."""
        written = 0
        async with self._client(timeout=300.0) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise PreFlightError(
                        f"download failed with HTTP {response.status_code}"
                    )
                try:
                    total = int(response.headers.get("content-length") or 0)
                except ValueError:
                    total = 0
                with dest.open("wb") as handle:
                    async for chunk in response.aiter_bytes(1024 * 512):
                        handle.write(chunk)
                        written += len(chunk)
                        self._set_progress(written, total)

    async def _fetch_md5(self, pbf_url: str) -> str | None:
        try:
            async with self._client(timeout=20.0) as client:
                response = await client.get(pbf_url + ".md5")
            if response.status_code != 200:
                return None
            token = response.text.strip().split()[0].lower()
            return token if len(token) == 32 else None
        except Exception:
            return None

    async def _run_build(self, cmd: list[str], job: dict[str, Any]) -> None:
        if shutil.which(cmd[0]) is None:
            raise PreFlightError(f"{cmd[0]} is not installed on this device")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise PreFlightError(f"could not start {cmd[0]}: {exc}") from exc
        proc = self._proc
        try:
            code = await proc.wait()
        finally:
            self._proc = None
        if code != 0:
            raise PreFlightError(f"{cmd[0]} exited with code {code}")

    # ---------------------------------------------------------------- pmtiles
    async def extract_pmtiles(self, region_id: str) -> dict[str, Any]:
        self._ensure_idle()
        region = rc.get_region(region_id)
        if region is None:
            raise PreFlightError(f"unknown region: {region_id}")
        job = self._new_job("extract_pmtiles", region_id)
        self._task = asyncio.create_task(
            self._run_extract(job, region), name=f"pmtiles-{region_id}"
        )
        await self._broadcast_safe()
        return {"job": self.job_dict()}

    async def _run_extract(self, job: dict[str, Any], region: dict[str, Any]) -> None:
        try:
            await self._extract_pmtiles_for(job, region, inner=False)
            if self._job is job and job["status"] == "running":
                self._complete("Offline map updated")
        except asyncio.CancelledError:
            if self._job is job and job["status"] == "running":
                self._cancel("The map job was cancelled.")
            raise
        except (PreFlightError, ValueError) as exc:
            if self._job is job:
                self._fail(str(exc))
        except Exception as exc:  # pragma: no cover
            log.exception("pmtiles extraction failed: %s", exc)
            if self._job is job:
                self._fail(str(exc) or exc.__class__.__name__)
        finally:
            self._cleanup_tmp(job["id"])
            await self._broadcast_safe()

    async def _pmtiles_build_url(self) -> str:
        if self.pmtiles_source_url:
            return self.pmtiles_source_url
        if shutil.which("pmtiles") is None:
            raise PreFlightError("the pmtiles command line tool is not installed")
        today = datetime.now(timezone.utc).date()
        async with self._client(timeout=15.0) as client:
            for offset in range(7):
                day = today - timedelta(days=offset)
                url = f"https://build.protomaps.com/{day.strftime('%Y%m%d')}.pmtiles"
                try:
                    response = await client.head(url)
                except Exception:
                    continue
                if response.status_code == 200:
                    length = response.headers.get("content-length")
                    if length is None or int(length) > 0:
                        return url
        raise PreFlightError("no recent Protomaps build is available")

    async def _extract_pmtiles_for(
        self, job: dict[str, Any], region: dict[str, Any], *, inner: bool
    ) -> None:
        if shutil.which("pmtiles") is None and not self.pmtiles_source_url:
            raise PreFlightError("the pmtiles command line tool is not installed")
        tmp = self._tmp_dir(job["id"])
        url = await self._pmtiles_build_url()
        bbox = region.get("bbox") or []
        if len(bbox) != 4:
            raise PreFlightError("this region has no bounding box")
        output = tmp / "region.pmtiles"
        self._update(
            stage="extracting_pmtiles" if inner else "downloading_pmtiles",
            message="Preparing the offline visual map",
            progress_pct=None,
        )
        bbox_arg = ",".join(f"{float(value):.4f}" for value in bbox)
        cmd = [
            "pmtiles",
            "extract",
            url,
            str(output),
            f"--bbox={bbox_arg}",
        ]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise PreFlightError(f"could not start pmtiles: {exc}") from exc
        proc = self._proc
        try:
            code = await proc.wait()
        finally:
            self._proc = None
        if code != 0:
            raise PreFlightError(f"pmtiles extract exited with code {code}")
        if not output.is_file() or output.stat().st_size < PMTILES_MIN_BYTES:
            raise PreFlightError("pmtiles produced an empty offline map")
        self._update(
            stage="installing_pmtiles",
            message="Installing the offline visual map",
            progress_pct=None,
        )
        self.maps_dir.mkdir(parents=True, exist_ok=True)
        target = self.maps_dir / "region.pmtiles"
        os.replace(output, target)
        settings = self.rt.user_settings
        settings.map_mode = "offline"
        settings.installed_pmtiles_region = region["id"]
        settings.pmtiles_version = max(1, int(settings.pmtiles_version or 1)) + 1
        self.rt.save_user_settings()
        await self.rt.broadcast()

    # ------------------------------------------------------------------ upload
    async def save_uploaded_valhalla(
        self, chunks: AsyncIterator[bytes], filename: str
    ) -> dict[str, Any]:
        self._ensure_idle()
        safe_name = Path(str(filename or "")).name
        if not safe_name or safe_name in (".", ".."):
            raise PreFlightError("a filename is required")
        job = self._new_job("upload_valhalla", None)
        tmp = self._tmp_dir(job["id"])
        target = tmp / safe_name
        total = 0
        self._update(stage="uploading", message="Receiving the Valhalla archive")
        try:
            with target.open("wb") as handle:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    handle.write(chunk)
                    total += len(chunk)
                    self._update(bytes_done=total, progress_pct=None)
            if total == 0:
                raise PreFlightError("the uploaded archive is empty")
            tar_path = await self._decompress_if_needed(target, tmp)
            ok, reason = self.rt.valhalla.validate_tiles_tar(tar_path)
            if not ok:
                raise PreFlightError(f"uploaded archive is not usable: {reason}")
            await self._install_tar(tar_path, "custom")
            final_bytes = (self.maps_dir / "valhalla_tiles.tar").stat().st_size
            self._complete("Valhalla tiles installed")
            await self._broadcast_safe()
            return {"ok": True, "bytes": int(final_bytes)}
        except (PreFlightError, ValueError) as exc:
            self._fail(str(exc))
            raise
        except asyncio.CancelledError:
            self._cancel("The upload was cancelled.")
            raise
        except Exception as exc:  # pragma: no cover
            log.exception("valhalla upload failed: %s", exc)
            self._fail(str(exc) or exc.__class__.__name__)
            raise PreFlightError(f"could not install the uploaded archive: {exc}") from exc
        finally:
            self._cleanup_tmp(job["id"])

    # ------------------------------------------------------------------- close
    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None


# --------------------------------------------------------------------- helpers


def _urlquote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_local_build_config(tiles_dir: Path, tar_path: Path, config_path: Path) -> None:
    builder = shutil.which("valhalla_build_config")
    if builder:
        cmd = [
            builder,
            "--mjolnir-tile-dir", str(tiles_dir),
            "--mjolnir-tile-extract", str(tar_path),
            "--mjolnir-concurrency", "1",
            "--mjolnir-admin", "",
            "--mjolnir-timezone", "",
            "--mjolnir-landmarks", "",
            "--mjolnir-transit-dir", "",
            "--mjolnir-transit-feeds-dir", "",
            "--mjolnir-traffic-extract", "",
            "--additional-data-elevation", "",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and result.stdout.strip():
            config_path.write_text(result.stdout, encoding="utf-8")
            return
    config_path.write_text(
        json.dumps(
            {
                "mjolnir": {
                    "tile_dir": str(tiles_dir),
                    "tile_extract": str(tar_path),
                    "concurrency": 1,
                    "admin": "",
                    "timezone": "",
                    "landmarks": "",
                    "transit_dir": "",
                    "transit_feeds_dir": "",
                    "traffic_extract": "",
                },
                "additional_data": {"elevation": ""},
            }
        ),
        encoding="utf-8",
    )


def _zstd_available() -> bool:
    try:
        from compression import zstd  # type: ignore[attr-defined]

        return hasattr(zstd, "decompress") or hasattr(zstd, "open")
    except Exception:
        pass
    try:
        import zstandard  # noqa: F401

        return True
    except Exception:
        return False


def _zstd_decompress_file(source: Path, dest: Path) -> None:
    """Stream-decompress ``source`` to ``dest``, preferring native ``zstd``."""
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        try:
            result = subprocess.run(
                [zstd_bin, "-d", "-f", "-q", str(source), "-o", str(dest)],
                capture_output=True,
            )
        except OSError as exc:
            raise RuntimeError(f"zstd failed: {exc}") from exc
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode(errors="replace") or "zstd failed")
        return

    try:
        from compression import zstd  # type: ignore[attr-defined]
    except ImportError:
        zstd = None
    if zstd is not None:
        open_fn = getattr(zstd, "open", None)
        if callable(open_fn):
            with open_fn(source, "rb") as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            return
        decoder_cls = getattr(zstd, "ZstdDecompressor", None)
        if decoder_cls is not None:
            decoder = decoder_cls()
            with source.open("rb") as src, dest.open("wb") as out:
                if hasattr(decoder, "copy_stream"):  # pragma: no cover - other builds
                    decoder.copy_stream(src, out)
                else:
                    for chunk in iter(lambda: src.read(1024 * 1024), b""):
                        out.write(decoder.decompress(chunk))
                    tail = getattr(decoder, "flush", None)
                    if callable(tail):
                        flushed = tail()
                        if flushed:
                            out.write(flushed)
            return

    try:
        import zstandard
    except ImportError:
        zstandard = None
    if zstandard is not None:
        with source.open("rb") as src, dest.open("wb") as out:
            zstandard.ZstdDecompressor().copy_stream(src, out)
        return

    raise RuntimeError("no zstd decoder is installed")
