#!/usr/bin/env python3
"""Whereabouts region build & publish tool.

Invoked by GitHub Actions (`.github/workflows/build-region.yml`) to turn one
Geofabrik extract into a Valhalla tile archive, publish it and maintain the
shared region catalog.  It is deliberately dependency-light: the standard
library plus the `docker`, `zstd`, `aws` and `gh` command line tools that are
already present on the runner.  It never imports boto3.

Three modes
-----------
build + publish (default when ``--region`` is given)::

    build_and_publish_region.py --region europe/portugal \
        --work-dir /mnt/work --repo owner/whereabouts \
        --out-meta /mnt/meta/portugal.json

merge catalog::

    build_and_publish_region.py --merge-catalog /mnt/meta --repo owner/whereabouts

list helper (used by the workflow's `plan` job)::

    build_and_publish_region.py --list-json --mode seed
    build_and_publish_region.py --list-json --mode existing --repo owner/whereabouts

Hosting
-------
By default archives are published as GitHub Release assets (the $0 path).
Very large extracts (> 1800 MiB compressed) are split into ``partNN`` files so
each stays under the GitHub Release per-file limit.  If ``R2_BUCKET`` and
``S3_ENDPOINT`` are set, the unsplit ``<slug>.tar.zst`` is uploaded to an
S3-compatible bucket (Cloudflare R2 or Backblaze B2) with ``aws s3 cp`` instead
and the metadata points at ``PUBLIC_CDN_BASE``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

IMAGE = "ghcr.io/valhalla/valhalla-scripted:3.9.3"
REPO_ROOT = Path(__file__).resolve().parents[2]
REGIONS_FILE = (
    REPO_ROOT / "addons" / "whereabouts" / "backend" / "data" / "geofabrik_regions.json"
)

# GitHub Releases reject individual assets above 2 GiB; stay comfortably under.
CHUNK_LIMIT = 1800 * 1024 * 1024
MIN_TAR_BYTES = 65536  # 64 KiB: small microstates like Monaco fit under 1 MiB
CATALOG_TAG = "catalog"
CATALOG_FILE = "regions.json"
META_SCHEMA_VERSION = 1

REGION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")


def log(message: str) -> None:
    print(message, flush=True)


def fail(message: str) -> NoReturn:
    print(f"ERROR: {message}", file=sys.stderr, flush=True)
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a command, echoing it, and fail loudly on a non-zero exit."""
    log("$ " + " ".join(str(part) for part in cmd))
    return subprocess.run(cmd, check=True, **kwargs)


def slugify(region_id: str) -> str:
    return region_id.replace("/", "--")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_size(path: Path) -> int:
    return path.stat().st_size


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def build_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def download(url: str, dest: Path) -> None:
    log(f"Downloading {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "whereabouts-ci"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, open(
            tmp, "wb"
        ) as handle:
            shutil.copyfileobj(response, handle, length=1024 * 1024)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        fail(f"download failed for {url}: {exc}")
    tmp.replace(dest)


# ---------------------------------------------------------------------------
# Region catalogue (geofabrik_regions.json)
# ---------------------------------------------------------------------------


def load_regions(path: Path | None = None) -> dict[str, dict]:
    """Return ``{region_id: {"name": ..., "pbf_url": ..., "seed_popular": bool}}``.

    Accepts the several shapes the catalogue may take: a top-level mapping of
    id -> object, an object with a ``regions`` mapping, a ``regions`` list, or a
    bare list of objects each carrying an ``id``.
    """
    path = Path(path) if path is not None else REGIONS_FILE
    if not path.exists():
        fail(
            f"region catalogue not found: {path} "
            "(expected addons/whereabouts/backend/data/geofabrik_regions.json)"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"could not read region catalogue {path}: {exc}")

    seed_ids: list[str] = []
    raw = data
    if isinstance(data, dict):
        if isinstance(data.get("seed_popular"), list):
            seed_ids = [str(item) for item in data["seed_popular"]]
        for key in ("regions", "data"):
            if isinstance(data.get(key), (dict, list)):
                raw = data[key]
                break

    regions: dict[str, dict] = {}
    if isinstance(raw, dict):
        for region_id, value in raw.items():
            entry = dict(value) if isinstance(value, dict) else {}
            entry.setdefault("name", region_id)
            regions[str(region_id)] = entry
    elif isinstance(raw, list):
        for value in raw:
            if not isinstance(value, dict) or "id" not in value:
                continue
            entry = dict(value)
            region_id = str(entry.pop("id"))
            entry.setdefault("name", region_id)
            regions[region_id] = entry
    else:
        fail(f"unexpected region catalogue structure in {path}")

    if not regions:
        fail(f"no regions parsed from {path}")

    for region_id in seed_ids:
        if region_id in regions:
            regions[region_id]["seed_popular"] = True
    return regions


def region_meta(region_id: str, regions: dict[str, dict] | None = None) -> dict:
    regions = regions if regions is not None else load_regions()
    if not REGION_ID_RE.match(region_id) or ".." in region_id:
        fail(f"invalid region id: {region_id!r}")
    if region_id not in regions:
        try:
            display: object = REGIONS_FILE.relative_to(REPO_ROOT)
        except ValueError:
            display = REGIONS_FILE
        fail(
            f"unknown region id {region_id!r}; it is not listed in {display}"
        )
    meta = regions[region_id]
    pbf_url = meta.get("pbf_url") or meta.get("url")
    if not pbf_url:
        fail(f"region {region_id!r} has no pbf_url in the catalogue")
    return {
        "id": region_id,
        "name": meta.get("name") or region_id,
        "pbf_url": pbf_url,
        "seed_popular": bool(meta.get("seed_popular")),
    }


def seed_popular_ids() -> list[str]:
    regions = load_regions()
    return sorted(rid for rid, meta in regions.items() if meta.get("seed_popular"))


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def fetch_pbf(meta: dict, work_dir: Path) -> Path:
    pbf_url = meta["pbf_url"]
    pbf_name = Path(urllib.parse.urlparse(pbf_url).path).name or "extract.osm.pbf"
    pbf_path = work_dir / pbf_name
    download(pbf_url, pbf_path)

    md5_path = work_dir / (pbf_name + ".md5")
    download(pbf_url + ".md5", md5_path)
    expected = md5_path.read_text(encoding="utf-8", errors="replace").split()[0].lower()
    if not re.fullmatch(r"[0-9a-f]{32}", expected):
        fail(f"unexpected .md5 content for {pbf_url}: {expected!r}")
    actual = md5_file(pbf_path)
    if actual != expected:
        fail(f"MD5 mismatch for {pbf_name}: expected {expected}, got {actual}")
    log(f"MD5 ok: {pbf_name} {actual}")
    return pbf_path


def build_tiles(meta: dict, work_dir: Path) -> Path:
    tar_path = work_dir / "valhalla_tiles.tar"
    for stale in (
        tar_path,
        work_dir / "valhalla_tiles",
        work_dir / "valhalla.json",
        work_dir / "admins.sqlite",
        work_dir / "timezones.sqlite",
    ):
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
        elif stale.exists():
            stale.unlink()

    container = f"whereabouts-build-{slugify(meta['id'])}"
    subprocess.run(["docker", "rm", "-f", container], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd = [
        "docker", "run", "--rm",
        "--name", container,
        "-v", f"{work_dir}:/custom_files",
        "-e", "use_tiles_ignore_pbf=False",
        "-e", "build_tar=True",
        "-e", "serve_tiles=False",
        "-e", "build_elevation=False",
        "-e", "build_admins=True",
        "-e", "build_time_zones=True",
        "-e", "use_default_speeds_config=True",
        "-e", "update_existing_config=True",
        "-e", "tile_urls=",
        "-e", "force_rebuild=True",
        IMAGE,
    ]
    try:
        run(cmd)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 137:
            fail(
                "build container was killed (exit 137), almost certainly OOM; "
                "add swap or a larger runner"
            )
        fail(f"docker build failed with exit code {exc.returncode}")
    if not tar_path.exists():
        fail(f"build finished but {tar_path} is missing")
    return tar_path


def verify_tar(tar_path: Path) -> int:
    size = file_size(tar_path)
    log(f"verifying {tar_path.name}: {size} bytes")
    if size < MIN_TAR_BYTES:
        fail(f"valhalla_tiles.tar is only {size} bytes; the build did not complete")
    with open(tar_path, "rb") as handle:
        head = handle.read(100)
    if b"index.bin" not in head:
        fail("valhalla_tiles.tar does not start with the tile index (index.bin)")
    return size


def compress(meta: dict, work_dir: Path, tar_path: Path) -> Path:
    out = work_dir / f"{slugify(meta['id'])}.tar.zst"
    out.unlink(missing_ok=True)
    run(["zstd", "-T0", "-9", "-f", str(tar_path), "-o", str(out)])
    if not out.exists() or file_size(out) == 0:
        fail(f"zstd did not produce {out}")
    return out


def split_archive(zst_path: Path, chunk_limit: int = CHUNK_LIMIT) -> list[Path]:
    """Split ``zst_path`` into ``.partNN`` files of at most ``chunk_limit`` bytes."""
    parts: list[Path] = []
    index = 0
    with open(zst_path, "rb") as src:
        while True:
            part = zst_path.with_name(f"{zst_path.name}.part{index:02d}")
            written = 0
            with open(part, "wb") as dst:
                while written < chunk_limit:
                    chunk = src.read(min(1024 * 1024, chunk_limit - written))
                    if not chunk:
                        break
                    dst.write(chunk)
                    written += len(chunk)
            if written == 0:
                part.unlink(missing_ok=True)
                break
            parts.append(part)
            index += 1
            if written < chunk_limit:
                break
    if not parts:
        fail(f"nothing to publish: {zst_path} is empty")
    return parts


# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------


def part_entry(url: str, path: Path) -> dict:
    return {"url": url, "bytes": file_size(path), "sha256": sha256_file(path)}


def publish_to_object_store(repo: str, meta: dict, zst_path: Path) -> list[dict]:
    bucket = os.environ["R2_BUCKET"]
    endpoint = os.environ["S3_ENDPOINT"]
    key = f"{slugify(meta['id'])}-{build_stamp()}.tar.zst"
    run(["aws", "s3", "cp", str(zst_path), f"s3://{bucket}/{key}",
         "--endpoint-url", endpoint])
    base = os.environ.get("PUBLIC_CDN_BASE") or f"{endpoint.rstrip('/')}/{bucket}"
    return [part_entry(f"{base.rstrip('/')}/{key}", zst_path)]


def gh_release_ensure(repo: str, tag: str, title: str) -> None:
    exists = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if exists.returncode != 0:
        run(["gh", "release", "create", tag, "--repo", repo,
             "--title", title, "--notes", f"Whereabouts region assets ({tag})."])


def publish_to_github_release(repo: str, meta: dict, zst_path: Path) -> list[dict]:
    slug = slugify(meta["id"])
    tag = f"tiles-{slug}"
    stamp = build_stamp()
    versioned = zst_path.with_name(f"{slug}-{stamp}.tar.zst")
    if versioned != zst_path:
        zst_path.replace(versioned)
    zst_path = versioned
    total = file_size(zst_path)
    if total > CHUNK_LIMIT:
        log(f"archive is {total} bytes; splitting into <= {CHUNK_LIMIT} byte parts")
        parts = split_archive(zst_path)
    else:
        single = zst_path.with_name(f"{zst_path.name}.part00")
        single.unlink(missing_ok=True)
        zst_path.replace(single)
        parts = [single]

    gh_release_ensure(repo, tag, f"Tiles: {meta['name']}")
    run(["gh", "release", "upload", tag, "--repo", repo, "--clobber",
         *[str(part) for part in parts]])

    base = f"https://github.com/{repo}/releases/download/{tag}"
    entries = [part_entry(f"{base}/{part.name}", part) for part in parts]
    log(f"published {len(entries)} part(s) to GitHub release {tag}")
    return entries


def write_meta(out_meta: Path, meta: dict, uncompressed_bytes: int,
               compressed_bytes: int, parts: list[dict]) -> None:
    payload = {
        "id": meta["id"],
        "name": meta["name"],
        "built_at": utc_now_iso(),
        "uncompressed_bytes": uncompressed_bytes,
        "compressed_bytes": compressed_bytes,
        "parts": parts,
    }
    out_meta.parent.mkdir(parents=True, exist_ok=True)
    out_meta.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    log(f"wrote metadata fragment {out_meta}")


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def download_catalog(repo: str, dest_dir: Path) -> Path | None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["gh", "release", "download", CATALOG_TAG, "--repo", repo,
         "--pattern", CATALOG_FILE, "--dir", str(dest_dir), "--clobber"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    candidate = dest_dir / CATALOG_FILE
    if result.returncode == 0 and candidate.exists():
        return candidate
    return None


def load_catalog(repo: str, dest_dir: Path) -> dict:
    path = download_catalog(repo, dest_dir)
    if path is None:
        return {"schema_version": META_SCHEMA_VERSION, "regions": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": META_SCHEMA_VERSION, "regions": {}}
    data.setdefault("schema_version", META_SCHEMA_VERSION)
    if not isinstance(data.get("regions"), dict):
        data["regions"] = {}
    return data


def _part_filename(url: str) -> str:
    return url.rsplit("/", 1)[-1]


def _is_recent_asset(asset: dict, min_age_seconds: int = 6 * 3600) -> bool:
    raw = asset.get("updated_at") or asset.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        ts = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts) < timedelta(seconds=min_age_seconds)


def prune_stale_release_assets(repo: str, tag: str, keep_names: set[str]) -> None:
    """Delete assets from ``tag`` whose names are not in ``keep_names``."""
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/tags/{tag}"],
        check=True, capture_output=True, text=True,
    )
    release = json.loads(result.stdout or "{}")
    for asset in release.get("assets", []):
        name = asset.get("name")
        asset_id = asset.get("id")
        if not name or asset_id is None or name in keep_names:
            continue
        if _is_recent_asset(asset):
            log(f"keeping recent asset {tag}/{name} (id {asset_id}) to avoid pruning concurrent builds")
            continue
        log(f"pruning stale asset {tag}/{name} (id {asset_id})")
        run(["gh", "api", "-X", "DELETE",
             f"repos/{repo}/releases/assets/{asset_id}"])


def merge_catalog(meta_dir: Path, repo: str, *, allow_empty: bool = False) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        catalog = load_catalog(repo, Path(tmp))
        regions = catalog["regions"]
        fragments = sorted(meta_dir.glob("*.json")) if meta_dir.exists() else []
        if not fragments:
            if allow_empty:
                log(f"no metadata fragments found in {meta_dir}; leaving catalog untouched")
                return
            fail(f"no metadata fragments found in {meta_dir}")
        updated: dict[str, tuple[set[str], set[str]]] = {}
        for fragment in fragments:
            try:
                entry = json.loads(fragment.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                fail(f"invalid metadata fragment {fragment}: {exc}")
            region_id = entry.get("id")
            if not region_id:
                fail(f"metadata fragment {fragment} has no 'id'")
            prev_names = {
                _part_filename(part["url"])
                for part in regions.get(region_id, {}).get("parts", [])
                if isinstance(part, dict) and part.get("url")
            }
            new_names = {
                _part_filename(part["url"])
                for part in entry.get("parts", [])
                if isinstance(part, dict) and part.get("url")
            }
            updated[region_id] = (new_names, prev_names)
            regions[region_id] = entry
            log(f"merged {region_id}")
        catalog["updated_at"] = utc_now_iso()
        out = Path(tmp) / CATALOG_FILE
        out.write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        gh_release_ensure(repo, CATALOG_TAG, "Whereabouts region catalog")
        run(["gh", "release", "upload", CATALOG_TAG, "--repo", repo, "--clobber",
             str(out)])
        log(f"catalog updated: {len(regions)} region(s)")
        for region_id, (new_names, prev_names) in updated.items():
            tag = f"tiles-{slugify(region_id)}"
            try:
                prune_stale_release_assets(repo, tag, new_names | prev_names)
            except Exception as exc:  # noqa: BLE001 - best effort cleanup
                log(f"WARNING: could not prune stale assets for {tag}: {exc}")


def list_json(mode: str, repo: str) -> None:
    if mode == "seed":
        ids = seed_popular_ids()
    elif mode == "existing":
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            if repo:
                catalog = load_catalog(repo, Path(tmp))
                ids = sorted(catalog["regions"].keys())
            else:
                ids = []
    else:
        fail(f"--mode must be 'seed' or 'existing', got {mode!r}")
    print(json.dumps(ids))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, publish and catalogue Whereabouts Valhalla regions.",
    )
    parser.add_argument("--region", help="region_id to build (e.g. europe/portugal)")
    parser.add_argument("--work-dir", help="scratch directory for PBF, build and zstd")
    parser.add_argument("--out-meta", help="path for the metadata fragment JSON")
    parser.add_argument("--merge-catalog", metavar="META_DIR",
                        help="merge *.json fragments in META_DIR into regions.json")
    parser.add_argument("--allow-empty", action="store_true",
                        help="succeed without updating if META_DIR has no fragments")
    parser.add_argument("--list-json", action="store_true",
                        help="print a JSON array of region ids and exit")
    parser.add_argument("--mode", choices=["seed", "existing"], default="seed",
                        help="which id list --list-json prints")
    parser.add_argument("--repo", help="GitHub repository owner/name")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.list_json:
        list_json(args.mode, args.repo or os.environ.get("GH_REPO", ""))
        return 0

    if args.merge_catalog:
        repo = args.repo or os.environ.get("GH_REPO")
        if not repo:
            fail("--repo (or GH_REPO) is required with --merge-catalog")
        merge_catalog(Path(args.merge_catalog), repo, allow_empty=args.allow_empty)
        return 0

    if not args.region:
        fail("--region is required (or use --merge-catalog / --list-json)")
    if not args.work_dir:
        fail("--work-dir is required with --region")
    if not args.out_meta:
        fail("--out-meta is required with --region")

    provider = os.environ.get("GITHUB_REPOSITORY", "")
    repo = args.repo or os.environ.get("GH_REPO") or provider
    if not repo:
        fail("--repo (or GITHUB_REPOSITORY) is required to publish")

    meta = region_meta(args.region)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    fetch_pbf(meta, work_dir)
    tar_path = build_tiles(meta, work_dir)
    uncompressed = verify_tar(tar_path)
    zst_path = compress(meta, work_dir, tar_path)
    compressed = file_size(zst_path)

    if os.environ.get("R2_BUCKET") and os.environ.get("S3_ENDPOINT"):
        log("publishing to object storage (R2/B2)")
        parts = publish_to_object_store(repo, meta, zst_path)
    else:
        log("publishing to GitHub Releases")
        parts = publish_to_github_release(repo, meta, zst_path)

    write_meta(Path(args.out_meta), meta, uncompressed, compressed, parts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
