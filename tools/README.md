# Whereabouts Phase 0 tools

Asset building, smoke checking and offline validation for the `valhalla_gb`
add-on (see `../addons/valhalla_gb/DOCS.md`).

Everything here runs on the **asset builder PC** (Windows, Docker Desktop), not
on Home Assistant OS. The add-on intentionally has no tile-building path: the
GAOS host only mmaps a pre-built `valhalla_tiles.tar`.

## Phase 0 checklist

| Plan step | Where |
|---|---|
| Pre-build `valhalla_tiles.tar` from Geofabrik GB PBF | `build_gb_tiles.ps1` |
| Extract `gb.pmtiles` for the Whereabouts UI | `extract_gb_pmtiles.ps1` |
| Copy both files into `/share/...` | manual (Samba / SSH add-on), paths printed by the scripts |
| Install and start `/addons/valhalla_gb` as a local app (first rename `legacy-config.yaml` to `config.yaml`) | Home Assistant UI |
| Verify the image end to end on the PC | `test_container.ps1` (synthetic extract, no downloads) |
| Verify add-on RAM < 1.2 GB | `smoke_test_valhalla.sh --container ...` (inside HAOS SSH) |
| Verify sample `/trace_attributes` < 150 ms | `smoke_test_valhalla.sh` / `smoke_test_valhalla.ps1` |
| Static checks on add-on files and fixtures | `validate_phase0.py` |

## Prerequisites

* Windows PC with Docker (WSL2 backend) and **16 GB+ RAM**. Parsing
  `great-britain-latest.osm.pbf` (~2.2 GB) peaks at 10-16 GB; do not attempt
  this on the 8 GB HAOS box.
* ~40 GB free disk on the PC (PBF 2.2 GB + build dir ~15 GB + tar 5-7 GB +
  PMTiles ~2-3 GB).
* PowerShell 7 (`pwsh`) and network access to `download.geofabrik.de`,
  `build.protomaps.com`, `github.com` and `ghcr.io`.
* Python 3 (`validate_phase0.py`, the smoke checks and `test_container.ps1`).
  Only `validate_phase0.py` and `make_test_extract.py` are stdlib-only; the
  response validator is too.

### Docker on this PC (WSL2, no docker on the Windows PATH)

This machine runs the Docker engine and CLI **inside WSL2 (Ubuntu)**; there is
no `docker.exe` on the Windows PATH. The PowerShell tools therefore locate
Docker through `tools/DockerHost.ps1`:

* `-DockerMode auto` (default) uses `docker.exe` when it answers, otherwise
  `wsl.exe -d <distro> -e docker ...`.
* `-DockerMode windows` / `-DockerMode wsl` force one path; `-WslDistro NAME`
  picks the distribution (default: the first one whose engine answers).
* In WSL mode host paths are translated with `wslpath` before being used in
  `-v`, so `C:\valhalla-gb-build` becomes `/mnt/c/valhalla-gb-build`. Passing
  the raw Windows path to the WSL daemon fails with `invalid volume
  specification`. In native mode the Windows path is passed through unchanged.
* Arguments are passed with `wsl.exe -e`, which preserves argv exactly. Do not
  switch these calls to `wsl.exe -- cmd`: `--` re-splits arguments, and a
  mount or JSON body containing spaces breaks.

Every tool prints a `docker : <version> via <how>` line first, so a wrong
engine shows up before any work starts. To check the detection on its own:

```powershell
pwsh -NoProfile -Command '. ./tools/DockerHost.ps1; Get-WhereaboutsDockerHost | Format-List'
```

Shell scripts (`smoke_test_valhalla.sh`) are unaffected: run them from a WSL
shell (`wsl -d Ubuntu`) where `docker` is on the PATH.

### WSL2 memory

Docker Desktop gives WSL2 roughly half of system RAM. On a 16 GB PC that is
~8 GB, which is the low end for a GB build. Copy `wslconfig.sample` to
`%USERPROFILE%\.wslconfig`, adjust `memory=12GB`, then:

```powershell
wsl --shutdown          # stops the Docker Desktop engine; restart Docker after
```

`build_gb_tiles.ps1` compares `.wslconfig` with the memory actually visible
inside the running distribution (they can differ after a config change) and
warns when the build is likely to be OOM-killed. It never edits `.wslconfig`.

## One-time asset build

### 1. Valhalla tiles

```powershell
pwsh -File tools/build_gb_tiles.ps1 -WorkDir C:\valhalla-gb-build
```

What it does:

1. Checks Docker, free disk and WSL2 memory.
2. Downloads `great-britain-latest.osm.pbf` into the work dir with the matching
   `.md5` from Geofabrik, and verifies it (skip with `-SkipChecksum`, reuse
   with `-PbfPath`).
3. Runs the pinned image
   `ghcr.io/valhalla/valhalla-scripted:3.9.3` with
   `build_tar=True`, `serve_tiles=False`, `build_elevation=False`,
   `build_admins=True`, `build_time_zones=True` against the local PBF
   (`use_tiles_ignore_pbf=False`). Expect 10-25 minutes.
4. Verifies the result: `valhalla_tiles.tar` exists, first tar entry is
   `index.bin`, size is plausible, and writes `valhalla_tiles.tar.sha256`.

Useful switches: `-Force` (rebuild even if a tar exists), `-KeepPbf` (keep the
PBF after success), `-SkipPbf` (only run Docker against an existing PBF).

Copy the tar to the HAOS box (Samba share or SSH add-on):

```
/share/valhalla/valhalla_tiles.tar
```

Copy the `.sha256` file too and check it on the HAOS side with
`sha256sum -c valhalla_tiles.tar.sha256` where available; a truncated Samba
copy is the most common reason a 5-7 GB file will not load.

### 2. Vector map (gb.pmtiles)

```powershell
pwsh -File tools/extract_gb_pmtiles.ps1 -OutDir C:\valhalla-gb-build
```

What it does:

1. Downloads the pinned `go-pmtiles` Windows release (`1.31.2`) into a fresh
   temp directory and verifies its SHA-256. If a future version is needed, pass
   `-PmtilesVersion` and `-ExpectedSha256` (the error prints the computed hash
   so it can be pinned deliberately).
2. Picks the newest Protomaps daily build (today, then up to 7 days back, via
   HTTP HEAD) unless `-Date YYYYMMDD` is given.
3. Runs
   `pmtiles extract https://build.protomaps.com/<date>.pmtiles gb.pmtiles --bbox=-8.7,49.8,2.1,60.9`
4. Validates the output header (`pmtiles show --header-json`): bounds inside
   the GB box, max zoom >= 14, and prints the file size.

`-DryRun` performs the range calculations without writing a file. Combine it
with `-Maxzoom 8` (or similar) for a quick, cheap check of network access, the
pinned CLI and the bbox; a full dry run still reads the whole build's index.

Copy the result to:

```
/share/whereabouts/gb.pmtiles
```

## Verifying the image on the PC (before copying anything to HAOS)

`test_container.ps1` builds `addons/valhalla_gb` and exercises it end to end
with a **synthetic 19-node extract** instead of the 2.2 GB Great Britain PBF,
so it finishes in about a minute and downloads nothing:

```powershell
pwsh -File tools/test_container.ps1
```

It builds a real two-tile `valhalla_tiles.tar` with the pinned
`valhalla-scripted:3.9.3` image from `tools/smoke/make_test_extract.py` (the
same A96 nodes as the smoke request), pads it past run.sh's 1 MiB size guard
with tar zero-blocks, and then starts the add-on exactly as HAOS would:
read-only `/share`, read-only container filesystem, no published ports. Checks:

* the image builds and its entrypoint is `/opt/whereabouts/run.sh`;
* a missing tar and a 4 KiB (truncated) tar both fail fast with clear errors;
* run.sh generates and validates `/data/valhalla.json`;
* `/share` is genuinely read-only from inside the container and nothing under
  the share changes;
* verbose `/status` reports `has_tiles: true`;
* the stock `tools/smoke/trace_attributes_request.json` maps back to the A96
  fixture and passes `validate_trace_response.py`;
* RSS from `docker stats` is under the 1.2 GB budget and the container is
  still healthy after the requests.

Exit codes: `0` pass, `1` at least one check failed, `3` Docker or Python
missing. `-KeepWorkDir` keeps the scratch directory (%TEMP%\whereabouts-valhalla-e2e
by default); the image is kept for faster reruns (`-SkipImageBuild`). It never
publishes a host port, talks to Home Assistant or deletes anything outside its
own work dir and containers.

For a combined check (or to hand the fixtures to another tool), a ready-made
pair lives outside the repo in `%TEMP%\whereabouts-phase0-artifacts\`:

```
share/valhalla/valhalla_tiles.tar          # 1.05 MiB valid extract (2 tiles)
requests/trace_attributes_request.json     # the stock smoke request (2512 B)
build/elgin-a96.osm.pbf                    # the synthetic source PBF + .geojson
```

`share/` can be bind-mounted read-only at `/share`; the tar passes run.sh's
1 MiB guard and loads `has_tiles: true`. Regenerate with
`test_container.ps1` (which rebuilds the same files) if the A96 fixture
changes.

## Verifying on HAOS

Copy `addons/valhalla_gb` to Home Assistant as a local app, rename its
`legacy-config.yaml` to `config.yaml`, install and start it, then from the HAOS
SSH add-on:

```sh
# copy the sample request into the share first, e.g. via Samba
# /share/valhalla/smoke/trace_attributes_request.json

docker exec addon_local_valhalla_gb curl -fsS http://127.0.0.1:8002/status

sh tools/smoke_test_valhalla.sh --docker-exec addon_local_valhalla_gb
```

`--docker-exec` streams the request file and the validator over stdin, so the
files only need to exist where the script runs (the HAOS host shell or a PC with
Docker access to the container). If the script runs directly on a host where
port 8002 is reachable (for example a temporary PC test container started with
`-p 8002:8002`), omit `--docker-exec` and pass `--url`.

The script:

* warms the tile cache (3 requests), then takes 15 samples of the same
  `/trace_attributes` POST and reports min / median / p95 / max latency;
* validates the JSON with `validate_trace_response.py` (Polyline6 at precision
  **6**, A96 road names, speed limits, matched points, confidence);
* reads `docker stats --no-stream` for the container and warns when RSS is at
  or above 1.2 GB.

Exit codes: `0` pass, `1` invalid response, `2` latency or RSS over budget in
`--strict` mode, `3` usage or connectivity error. Without `--strict` a budget
miss prints a warning and still exits `0`, because desktop-Docker timings are
not comparable to the HAOS host.

From the PC against a container use the PowerShell version, which finds Docker
through `DockerHost.ps1` (WSL included):

```powershell
# no published port needed (recommended)
pwsh -File tools/smoke_test_valhalla.ps1 -Container <container-name>

# or against a published port
pwsh -File tools/smoke_test_valhalla.ps1 -Url http://127.0.0.1:8002
```

### `/status` and `has_tiles`

Valhalla 3.9.x only includes `has_tiles` (and `has_admins`, `bbox`, ...) in a
**verbose** status response, and verbose must be requested with a POST body:

```sh
curl -sS -X POST -H 'Content-Type: application/json' \
  -d '{"verbose":true}' http://127.0.0.1:8002/status
```

`GET /status?verbose=true` returns the short form without `has_tiles`. Both
smoke scripts therefore use the POST; if a future Valhalla drops the field they
fall back to the `trace_attributes` result as proof that tiles loaded.

`gb.pmtiles` extraction was smoke-tested locally with `--maxzoom 6` (1.3 MB
archive, header and `pmtiles verify` checked); the full all-zoom extraction was
not run here because it downloads ~2 GB.

### Interpreting the results

* **RAM**: the target is physical RSS under 1.2 GB on HAOS. `top` inside the
  container shows a VIRT roughly the size of the tar (mmap); only RSS matters.
  The shared tile cache is capped by `max_cache_size_mb` (512 MiB default) and
  `mjolnir.global_synchronized_cache: true` makes that one budget for all
  workers instead of per thread.
* **Latency**: 150 ms is the plan's target on the HAOS host for a warm request.
  Docker Desktop on a desktop CPU is not comparable; the scripts therefore warn
  rather than fail unless `--strict` is passed. The first request after start
  also loads the tar index and will be slower; that is why warm-up samples are
  discarded. Measured through `docker exec` the number includes exec startup,
  so it is only useful as a sanity check.
* **`tileset_last_modified` / `has_tiles`** in the verbose `/status` are the
  fastest way to confirm the tar actually loaded: `has_tiles` is only true when
  the extract contains tiles.

## Offline validation (no Docker needed)

```sh
python -I tools/validate_phase0.py
```

Checks, all read-only:

* app store: `addons/whereabouts` is the only folder with a `config.*` file, so
  Home Assistant offers nothing else;
* `addons/valhalla_gb/legacy-config.yaml`: key set, `arch` is amd64, share mount is
  `read_only: true`, **no `ports:` block**, options match the schema and the
  defaults sit inside the declared ranges;
* `Dockerfile`: base image is tag-pinned (not `latest`), scripts are copied,
  no tile-building command is present;
* `run.sh` / `make_valhalla_config.sh`: `bash -n` syntax check, absolute-path
  and range guards present, no writes into `/share`, no
  `valhalla_build_tiles`/`tile_urls`/`wget`/`apt-get` calls;
* smoke fixtures: valid JSON, Polyline6 decodes at precision 6 to the expected
  A96 nodes, timestamps increase, request uses `map_snap`,
  `use_timestamps: true` and the attribute filter from the plan;
* if `valhalla_build_config` (or a Python copy of it) is available via
  `VALHALLA_BUILD_CONFIG`, the exact `make_valhalla_config.sh` flag set is run
  and the generated JSON is checked for the expected keys and values; otherwise
  that check is skipped and reported as skipped.

It cannot validate the full Great Britain tar, the real HAOS memory profile or
add-on installation; those need the smoke step above. The image itself can be
validated on the PC with `test_container.ps1` (synthetic extract).

`VALHALLA_BUILD_CONFIG` can point at a wrapper so the real 3.9.3 binary is
used without installing Valhalla:

```sh
printf '%s\n' '#!/bin/sh' \
  'exec docker run --rm -i --entrypoint valhalla_build_config ghcr.io/valhalla/valhalla-scripted:3.9.3 "$@"' \
  > /tmp/vbcfg && chmod +x /tmp/vbcfg
VALHALLA_BUILD_CONFIG=/tmp/vbcfg python3 -I tools/validate_phase0.py
```

## Refreshing assets (every 3-6 months)

1. Re-run `build_gb_tiles.ps1 -Force` and `extract_gb_pmtiles.ps1 -Force`.
2. Copy the new files to `/share/valhalla/` and `/share/whereabouts/`.
3. Restart the `valhalla_gb` add-on (it regenerates `/data/valhalla.json`).
4. Run the smoke check; optionally re-match stored trips in `whereabouts`.

Geofabrik rebuilds `-latest.osm.pbf` daily, and Protomaps publishes a build
daily, so always download the checksum at the same moment as the data. Keep the
previous tar until the new one passes the smoke check.

## Setup caveats

* Verified on this PC against Docker 29.8.2 inside WSL2 Ubuntu with
  `valhalla-scripted:3.9.3`: image build, synthetic tile build, real container
  start, read-only `/share`, `/status`, `/trace_attributes`, both smoke scripts
  (`-Container`/`-Url`, `--docker-exec`/`--url`) and `validate_phase0.py` with
  the real `valhalla_build_config`. The full Great Britain PBF build and the
  Protomaps download were **not** run here (size); treat the first real run as
  a review, especially if a newer Valhalla prints different flags.
* `build_gb_tiles.ps1` itself was exercised end to end on the synthetic PBF
  (Docker path, mount translation, log streaming). Its final size check rejects
  anything under 1 GiB by design, so it correctly refuses the synthetic output.
* The image tag is pinned to `3.9.3`. Bumping it requires re-checking the
  `valhalla_build_config` flag list; `make_valhalla_config.sh` and
  `validate_phase0.py` assume the 3.9.x option names.
* `.wslconfig` is documented but never modified by these scripts.
* `gb.pmtiles` is not consumed by the `valhalla_gb` add-on; it belongs to the
  Phase 1+ `whereabouts` UI and is staged at `/share/whereabouts/` for later.
* The add-on's bind mount is read-only; do not "fix" permission errors by
  making `/share` writable.
* `test_container.ps1` pads the synthetic tar to 1 MiB with zero blocks so it
  passes run.sh's real size guard; that is test scaffolding, not a relaxation
  of the add-on (run.sh is unchanged and still rejects a small extract).
