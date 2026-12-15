# Whereabouts 2.0 (formerly RoadTrack)

Self-hosted journey tracking for Home Assistant OS (HAOS), built from
[`plan.pdf`](plan.pdf): a single multi-arch add-on with a FastAPI backend, a MapLibre UI served
through HA Ingress, and a built-in Valhalla map-matching service. Whereabouts 2.0 works worldwide:
register a device, pair an iPhone logger (Overland or OwnTracks), and watch trips being matched
against real roads — with an online world map immediately, or with offline regional maps and local
route matching that you install from inside the add-on.

> **Status.** The 2.0 add-on, backend, UI and asset/workflow tooling are present in this tree.
> Local checks are described in §7, and HAOS/tunnel/phone/vehicle deployment checks in §9 remain
> unverified; the calibration worksheet in §10 is empty on purpose. RAM and latency figures below
> are targets, not measurements.

## What's new in 2.0

- **Renamed to Whereabouts.** Formerly RoadTrack 1.x, now packaged as the unified `whereabouts`
  add-on (with automatic legacy fallback for `roadtrack.db`, `roadtrack_settings.json`, and
  `/share/roadtrack/gb.pmtiles`).
- **Single multi-arch Home Assistant add-on** (`amd64` + `aarch64`), installable from this
  repository via [`repository.yaml`](repository.yaml). The separate `valhalla_gb` add-on is no
  longer needed.
- **Built-in managed Valhalla.** `valhalla_service` runs internally inside the `whereabouts`
  container (loopback `127.0.0.1:8002`, no published ports) only when local tiles exist. The
  container always boots cleanly without tiles; the UI, ingestion and GPS-only tracking still work.
- **Online and offline visual maps.** Instant worldwide OpenFreeMap online mode (or your own custom
  MapLibre style URL), or offline regional PMTiles extracted inside the add-on with `go-pmtiles`.
- **Worldwide 191-region catalog and self-growing cloud builds.** Built-in Geofabrik catalog
  covering most countries worldwide, plus US states, Canadian provinces and UK nations/regions. If
  a region is already hosted, Whereabouts downloads it immediately. If it is not hosted, you can
  explicitly opt in to request a cloud build through the Cloudflare Worker relay and GitHub Actions:
  only the **region ID** is sent, the build takes roughly 5–15 minutes, the archive is downloaded
  automatically when ready, and it is added for future users too.
- **Hosting regions larger than 2 GB.** GitHub Releases builds automatically split archives over
  1.8 GiB into verified `.partNN` chunks ($0/month). Drop-in Cloudflare R2 or Backblaze B2
  object-storage URLs are also supported — see [`cloud/worker/README.md`](cloud/worker/README.md).
- **Remote Valhalla option.** Bring your own Valhalla URL and API key. Remote matching defaults
  explicitly to **trip-end matching only**: raw GPS stays live during the drive and only 1–2
  requests are sent at trip end (~99% fewer API calls). Live remote snapping is available only as
  an explicit opt-in.
- **GPS-only mode.** Works with zero Valhalla setup (`valhalla_mode: off`). Trips are stored as
  `unmatched` and can be matched later at any time with **Re-match Trip**.
- **Worldwide speed limits.** Supports exact metric (km/h) limits and worldwide 5 mph imperial
  increments — no longer locked to UK 20–70 mph bands.
- **Backup friendly.** `/data/maps/` is excluded from Home Assistant add-on backups via
  `backup_exclude: ["maps/*"]` in [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml).

## What is in this repository

| Path | Purpose |
|---|---|
| [`repository.yaml`](repository.yaml) | Home Assistant add-on repository metadata. Add this repository in the add-on store to install Whereabouts (replace the `OWNER` placeholder in `url:` before publishing your fork). |
| [`addons/whereabouts/`](addons/whereabouts) | The single Whereabouts add-on: FastAPI backend, trip finalisation worker, built-in Valhalla manager, MapLibre UI on Ingress port `8099`, token-protected ingestion on published host port `8125`, SQLite (WAL) at `/data/whereabouts.db`, optional MQTT Discovery. See [`addons/whereabouts/README.md`](addons/whereabouts/README.md). |
| [`addons/valhalla_gb/`](addons/valhalla_gb) | **Deprecated legacy 1.x add-on**, retained only for users still on RoadTrack 1.x. See [`addons/valhalla_gb/DOCS.md`](addons/valhalla_gb/DOCS.md). |
| [`tools/`](tools) | PC-side asset tooling (manual Valhalla/PMTiles builds), CI build/publish scripts and offline validation. Follow [`tools/README.md`](tools/README.md). |
| [`cloud/worker/`](cloud/worker) | Cloudflare Worker region relay + region catalog API. See [`cloud/worker/README.md`](cloud/worker/README.md). |
| [`.github/workflows/build-region.yml`](.github/workflows/build-region.yml) | GitHub Actions workflow that builds and publishes requested/seed regions. |
| `plan.pdf` | Original specification. |

The PC is only an optional **asset builder** for manual/offline builds; normal region builds run
in GitHub Actions. On this development PC Docker may come from Docker Desktop (WSL2 backend) or from
a Docker engine installed inside a WSL distro (this machine has the latter: `docker` inside Ubuntu,
nothing on the Windows PATH). The PowerShell tools detect both (`-DockerMode auto`, or force
`windows`/`wsl`); details and path-translation rules are in [`tools/README.md`](tools/README.md).
Do **not** build Valhalla tiles on the HAOS box: parsing a large `*.osm.pbf` peaks at 10–16 GB and
gets OOM-killed on an 8 GB host.

## Assumed host (targets, not measurements)

HAOS on Intel 8th gen, 8 GB RAM, ~168 GB free disk, two iPhones, no OBD-II hardware.

| Component | Target RAM | Target disk |
|---|---|---|
| HAOS + Core + existing add-ons | ~1.5–2.5 GB | baseline |
| `whereabouts` (UI + ingest + worker, no local Valhalla) | ~150–300 MB | ~0.5–2 GB (`/data/whereabouts.db`) |
| `whereabouts` built-in Valhalla, when local tiles are present | adds ~0.5–1.2 GB (`max_cache_size_mb: 512`) | `/data/maps/valhalla_tiles.tar` (or legacy `/share/valhalla/valhalla_tiles.tar`) |
| Offline regional PMTiles | negligible (served as static files) | `/data/maps/` (one archive per installed region) |
| **Added total** | **~0.2–1.5 GB** depending on matching mode | **~1–12 GB** depending on installed regions |

The add-on declares `arch: amd64` and `aarch64`; [`addons/whereabouts/build.yaml`](addons/whereabouts/build.yaml)
builds both from `ghcr.io/valhalla/valhalla-scripted:3.9.3`, which already contains the Valhalla
binaries.

## Upgrading from RoadTrack 1.0.5

1. Install the `whereabouts` add-on (2.0.0) from the repository (or copy `addons/whereabouts` into
   `local_apps` alongside your preserved `/data` directory).
2. Existing legacy `/data/roadtrack.db` and `/data/roadtrack_settings.json` are detected
   automatically on startup when `/data/whereabouts.db` / `/data/whereabouts_settings.json` are not
   yet present; registered devices, tokens and trip history carry over and the schema migrates on
   startup. *(Note: MQTT entity IDs and HA bus events now use the `whereabouts_` prefix rather than
   `roadtrack_`, so update HA automations accordingly.)*
3. Existing GB assets are detected automatically on startup:
   - `/share/valhalla/valhalla_tiles.tar` is used by the built-in Valhalla matcher (startup checks
     `/data/maps/valhalla_tiles.tar` first, then an explicitly configured `tiles_tar`, then this
     legacy path).
   - Legacy `/share/roadtrack/gb.pmtiles` is still detected automatically when `/share/whereabouts/gb.pmtiles`
     and `/data/maps/region.pmtiles` are absent, so GB users do not have to re-download anything.
4. Start Whereabouts 2.0 and verify the UI, live position, trip history and matching.
5. Once 2.0 is running and verified, stop and uninstall the legacy `valhalla_gb` add-on. Removing it
   does not delete your configuration or tiles.

If you previously set `valhalla_url: http://local-valhalla-gb:8002`, clear it (or leave the default
blank) so 2.0 uses its built-in matcher; keeping the old URL after uninstalling `valhalla_gb` would
point matching at a service that no longer exists.

## 1. Install the Whereabouts add-on on HAOS

### Option A — add this repository (recommended)

In Home Assistant go to **Settings → Add-ons → Add-on store → ⋮ → Repositories**, add your
repository URL (for example `https://github.com/OWNER/whereabouts`, using the owner set in
[`repository.yaml`](repository.yaml)), reload, and install **Whereabouts**. No separate `valhalla_gb`
add-on is required.

### Option B — local apps

Local add-ons live in the Supervisor's `apps/local` folder, exposed as the **`local_apps`** Samba
share (older installs call it `addons`). Copy only `addons/whereabouts` there so the Supervisor sees
`local_apps/whereabouts/config.yaml`. Copy the directory **without** `frontend/node_modules`,
`frontend/dist`, `__pycache__`, `.pytest_cache` or any database: the image build recreates the UI
bundle and the caches are host artefacts (the add-on's `.dockerignore` excludes them from the build
context, so a stray copy is harmless — but do not copy a 300 MB `node_modules` over SMB).

The Supervisor **builds the image on the HAOS host** on first install (a Node 22 stage for the
frontend, then Python dependencies, then architecture-specific `go-pmtiles`). That needs internet
access, a few GB of free disk and several minutes; the Valhalla base image alone is ~700 MB. If you
would rather not build on the box, build/push the multi-arch image elsewhere and add an `image:`
key to `config.yaml`.

### `whereabouts` options (from [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml), v2.0.0)

| Option | Default | Allowed | Effect |
|---|---|---|---|
| `valhalla_mode` | `auto` | `auto`, `local`, `remote`, `off` | Routing/matching source. `auto` uses the built-in local Valhalla when a usable tile archive is present, otherwise falls back to GPS-only; `local` forces the built-in service; `remote` uses the remote Valhalla URL/API key saved in the UI; `off` is GPS-only (no matching). The UI can also override this per household. |
| `map_mode` | `auto` | `auto`, `online`, `offline` | Basemap source. `auto` uses installed offline PMTiles when available and otherwise the instant online world map; `online` uses OpenFreeMap (or a custom MapLibre style URL set in the UI); `offline` uses only installed regional PMTiles. |
| `valhalla_url` | `""` | string | Optional Valhalla endpoint URL override. Leave blank to use the built-in service or the remote credentials configured in the UI. |
| `pmtiles_path` | `/share/whereabouts/gb.pmtiles` | string | Manually staged / legacy offline PMTiles archive served by the UI (falls back automatically to `/share/roadtrack/gb.pmtiles`). A missing file returns 404 to the map; nothing else breaks. Region maps downloaded in the UI live in `/data/maps/`. |
| `tiles_tar` | `""` | string | Optional explicit Valhalla tile archive path. Blank auto-detects, in order: `/data/maps/valhalla_tiles.tar`, a configured path, then legacy `/share/valhalla/valhalla_tiles.tar`. |
| `server_threads` | `2` | 1–4 | Built-in Valhalla worker threads per stage. |
| `max_cache_size_mb` | `512` | 256–2048 | Shared tile-cache budget for built-in Valhalla (one budget for all workers). |
| `catalog_url` | `""` | string | Optional URL of a merged region catalog (`regions.json`, e.g. a Worker `/catalog` URL). Blank uses the bundled 191-region catalog. |
| `worker_url` | `""` | string | Optional Cloudflare Worker relay base URL used to request cloud builds of unhosted regions. Blank disables cloud build requests (hosted regions still download normally). |
| `units` | `imperial` | `imperial` or `metric` | UI display units only. Speed limits support exact metric km/h and worldwide 5 mph imperial increments. |
| `speed_tolerance_pct` | `10` | 0–25 | Speeding needs `observed > limit × (1 + pct/100) + mph`. |
| `speed_tolerance_mph` | `2` | 0–10 | As above; the excess must persist ≥5 s (and ≥2 fixes). |
| `trip_dwell_seconds` | `180` | 60–600 | Stationary time before a trip finalises outside HA Zones. |
| `zone_dwell_seconds` | `90` | 30–300 | Shorter dwell allowed inside a known HA Zone. |
| `harsh_brake_mps2` | `-3.5` | -8.0 to -1.5 | Longitudinal deceleration threshold (~0.36 g). |
| `rapid_accel_mps2` | `3.0` | 1.5–8.0 | Longitudinal acceleration threshold (~0.31 g). |

UI-level household settings (map mode, custom online style URL, routing mode, remote Valhalla URL
and API key, region selection, and the opt-in for live remote snapping) are stored separately in
`/data/whereabouts_settings.json` (with automatic fallback from legacy `/data/roadtrack_settings.json`).
The remote API key is written with mode `0600` and is never returned
by the API. Note that `backup_exclude: ["maps/*"]` excludes `/data/maps/` from add-on backups, while
this small settings file and `whereabouts.db` are kept.

`whereabouts` exposes Ingress (`ingress_port: 8099`, sidebar panel "Whereabouts") and publishes
`8125/tcp` on the host. The UI listener answers only requests whose TCP peer is HA Ingress
(`172.30.32.2`) or loopback; `X-Forwarded-For` is deliberately not trusted, so the guard cannot be
spoofed. Never route 8099 or the Ingress URL through a tunnel — Ingress + HA auth/MFA is the whole
authentication story for the UI. See [`addons/whereabouts/README.md`](addons/whereabouts/README.md) for
the overrides (`WHEREABOUTS_INGRESS_TRUSTED_IPS`, `WHEREABOUTS_ENFORCE_INGRESS_GUARD`).

Places are synced from HA `zone.*` states at startup and every 5 minutes (an HA outage keeps the
previous places rather than deleting them). Trip modes `auto`, `bicycle` and `pedestrian` are
chosen from speed and the phone's motion activity, not from an option.

MQTT Discovery (optional Mosquitto broker, `mqtt:want`) publishes
`device_tracker.whereabouts_<device>`, `sensor.whereabouts_<device>_current_road` and
`sensor.whereabouts_<device>_last_trip`, where `<device>` is the slug of the name you typed when
creating the device (`Mauro's iPhone` → `whereabouts_mauro_s_iphone`). Events
`whereabouts_trip_started`, `whereabouts_trip_ended`, `whereabouts_place_entered` and
`whereabouts_place_exited` are fired on the HA event bus via `homeassistant_api`. Nothing sends phone
notifications: write your own automation on those events.

### Built-in Valhalla lifecycle (2.0)

- On startup the backend looks for a usable tile archive (see `tiles_tar` above). If none exists,
  the embedded service stays stopped (`no_tiles`) and the add-on still boots normally.
- When tiles exist, it writes a lean runtime config to `/data/valhalla.json` (tar-only extract,
  shared cache, `trace_attributes`/`trace_route`/`locate`/`status` endpoints) and starts
  `valhalla_service` on `127.0.0.1:8002` inside the container. Heavy regions are never built on
  HAOS — pre-built tiles are downloaded (with optional RAM-checked local builds only for small
  regions that fit the host).
- The service is managed with a health check and watchdog restart (exponential backoff, capped at
  60 s). It is not published on any port or on the Supervisor network.
- Without local tiles but with a remote Valhalla configured, matching can run at trip end; with
  neither, trips are kept as `unmatched` and can be matched later.

## 2. Maps, regions and speed limits

### Online maps (zero setup)

With `map_mode: online` (or `auto` with no offline map installed) the UI loads a worldwide MapLibre
basemap from OpenFreeMap. You can instead point the UI at a custom MapLibre style URL. Online mode
makes third-party network requests from your browser to the tile/style host; offline mode does not.

### Offline regional maps

In the UI, choose a region from the built-in **191-region Geofabrik catalog** (most countries
worldwide, US states, Canadian provinces, UK nations/regions such as England, Scotland and Wales).
Whereabouts extracts the region's PMTiles inside the add-on using `go-pmtiles` and stores it under
`/data/maps/`. That directory is excluded from HA backups by `backup_exclude: ["maps/*"]`, because
offline maps are re-downloadable.

If a region is **already hosted**, Whereabouts downloads it immediately (no cloud build needed). If
it is **not hosted**, you can explicitly opt in to request a cloud build:

1. Whereabouts sends **only the region ID** (for example `europe/portugal`) to the configured
   Cloudflare Worker relay (`POST /request`). No account, device or location data is sent.
2. The Worker deduplicates in-flight requests, applies per-IP and global rate limits, and triggers
   [`.github/workflows/build-region.yml`](.github/workflows/build-region.yml) via
   `repository_dispatch`.
3. The wait is typically **5–15 minutes**; the UI shows the build status. When the region is
   published, Whereabouts downloads it automatically and it is available to future users as well.
4. Rate limiting hashes `CF-Connecting-IP` in memory with an hourly salt purely for rate limiting;
   the Worker holds no user data. Details: [`cloud/worker/README.md`](cloud/worker/README.md).

Regions larger than 2 GiB are automatically published by GitHub Actions as verified `.partNN` chunks
in GitHub Releases (threshold 1.8 GiB, $0/month). For single-object hosting on Cloudflare R2 or
Backblaze B2, set the optional repository secrets/variable described in
[`cloud/worker/README.md`](cloud/worker/README.md); no app change is needed.

### Local tile archive (optional)

You can still pre-build a `valhalla_tiles.tar` on a PC with [`tools/README.md`](tools/README.md) and
drop it at `/data/maps/valhalla_tiles.tar`, at the path set in `tiles_tar`, or at the legacy
`/share/valhalla/valhalla_tiles.tar`. Keep the `.sha256` next to any manually copied tar and check
it on the HAOS side (`sha256sum -c`, where available); a truncated Samba copy is the usual reason a
tile archive will not load. Refresh manual assets every 3–6 months and re-run **Re-match Trip** on
older trips if you want them scored against the new map.

### GPS-only mode and remote Valhalla

- **GPS-only (`valhalla_mode: off` or no tiles / no remote configured):** tracking, trip storage,
  live raw GPS and the UI all work without any Valhalla. Finished trips are stored with status
  `unmatched` (raw path, no road-matched polyline or road-limit scoring) and can be matched later
  with **Re-match Trip** once local tiles or remote Valhalla are configured.
- **Remote Valhalla (`valhalla_mode: remote`):** configure your own Valhalla URL and API key in the
  UI (API key auth modes: query parameter, Bearer header, or `X-Api-Key`). By default remote matching
  runs at **trip end only**: raw GPS stays live during the drive and only 1–2 requests are sent when
  the trip finishes (~99% fewer API calls than per-fix snapping). Enabling live remote snapping is a
  separate, explicit opt-in because it sends trip geometry off-device continuously. Failed remote
  matching leaves the trip `match_failed`/re-matchable and never blocks ingestion.

### Speed limits

Whereabouts supports road speed limits worldwide: exact metric limits (km/h) and worldwide 5 mph
imperial increments, rather than rounding everything to UK 20–70 mph bands. Speeding detection still
uses the `speed_tolerance_pct` / `speed_tolerance_mph` options and requires ≥5 s of continuous
excess.

## 3. Create devices and pair the iPhones

1. Open Whereabouts from the HA sidebar (Ingress). It sits behind HA auth/MFA and, by default, is
   shown only to administrators.
2. Add one device per person. The UI shows the **one-time bearer token** once; the server stores
   only its SHA-256 hash and never displays it again. Duplicate names are rejected.
3. **Lost or exposed token:** open **Manage devices** (in the People panel header, or from the
   add-phone dialog) and choose **Replace token** for that device. Confirm by device name: the old
   token stops working immediately and the new token is shown once in the same one-time token
   dialog; trip history is kept. Update the logging app on that phone with the new token.
4. **Never-used device:** under **Manage devices**, a device with no fixes yet also offers
   **Remove unused device**. Confirm by device name; removal is immediate and cannot be undone and
   is refused (`409`) once any data exists for that device.

   If you need to delete a device that already has history, or cannot reach the UI, take a backup,
   stop the add-on, and remove that device and its rows from inside the container (the image has
   Python, so no `sqlite3` CLI is needed; current Supervisors name the container
   `app_local_whereabouts`, older ones `addon_local_whereabouts`):

   ```sh
   docker exec -it app_local_whereabouts python3 - <<'PY'
   import sqlite3
   name = "Mauro's iPhone"                  # the name shown in Whereabouts
   db = sqlite3.connect("/data/whereabouts.db")
   (device_id,) = db.execute("SELECT id FROM devices WHERE name = ?", (name,)).fetchone()
   trips = "SELECT id FROM trips WHERE device_id = ?"
   for sql, arg in (
       (f"DELETE FROM driving_events WHERE trip_id IN ({trips})", device_id),
       (f"DELETE FROM trip_edges WHERE trip_id IN ({trips})", device_id),
       (f"UPDATE raw_points SET trip_id = NULL WHERE trip_id IN ({trips})", device_id),
       ("DELETE FROM trips WHERE device_id = ?", device_id),
       ("DELETE FROM raw_points WHERE device_id = ?", device_id),
       ("DELETE FROM devices WHERE id = ?", device_id),
   ):
       db.execute(sql, (arg,))
   db.commit()
   PY
   ```

   Start the add-on again and create a fresh device; update the phone. Restoring a backup taken
   before the exposure has the same effect. Treat the token like a password, one per phone, never
   in a URL, a log or a repository.

### iOS logger settings (starting points — tune on the road)

| Setting | Overland (iOS) | OwnTracks (iOS) + CarPlay/Bluetooth Shortcut |
|---|---|---|
| Logging mode | Continuous, Activity Type: Automotive | Significant while parked; Move Mode while connected to car |
| Distance filter | 10–15 m (5 m for tight town roundabouts) | `locatorDisplacement`: 20–25 m (Move Mode) |
| Time interval | 3–5 s while moving | `locatorInterval`: 10–15 s (Move Mode) |
| Upload / batch | 15 s while driving | Immediate HTTP POST per fix |
| Endpoint | `https://<ingest-host>/ingest/overland` | `https://<ingest-host>/ingest/owntracks` |
| Auth | Access token field (sent as `Authorization: Bearer`) | `HTTP Headers`: `Authorization: Bearer <token>` |

Both phones need **Always Allow** location, **Precise Location** and **Background App Refresh**.
Low Power Mode or force-quitting the logger suspends background fixes until it is reopened; queued
batches replay in order when upload resumes.

Two logger-specific details matter:

- **Overland deletes points from its queue only when the reply contains `"result": "ok"`.** Whereabouts
  replies `{"result": "ok", "stored": n, "valid": n, "rejected": n, ...}`, so no Overland setting is
  needed. You can ignore *Consider HTTP 2XX Successful*, which some Overland builds do not have
  anyway.
- **OwnTracks iOS sends the `HTTP Headers` field verbatim** on its HTTP POSTs (verified in the
  upstream iOS source), so `Authorization: Bearer <token>` works. Separate multiple headers with
  the two literal characters `\n`. Do not also enable Basic auth. If your installed build lacks the
  field, use Overland. Keep `tls` on: the tunnel gives you HTTPS.

The backend drops fixes it cannot trust: accuracy worse than 50 m, implied speed above 61 m/s,
timestamps more than 15 minutes in the future, and slow (< 1 m/s), non-automotive fixes within 30 m
of the parked anchor. Rejected fixes are still archived with a reason. Worth knowing when comparing
"points sent" with "points stored".

## 4. Cloudflare Tunnel: limited ingestion routing

Remote 4G/5G uploads go only to the 8125 ingestion listener on a dedicated subdomain (e.g.
`track-ingest.yourdomain.co.uk`). Do **not** route Ingress/8099 or the UI through the tunnel.

With the community `cloudflared` add-on (`additional_hosts`), the service value uses the
Supervisor-internal DNS name:

```yaml
additional_hosts:
  - hostname: track-ingest.yourdomain.co.uk
    service: http://local-whereabouts:8125
```

Only if you run cloudflared with `host_network` (or from another machine) does it need
`http://<haos-lan-ip>:8125` instead. Since 8125 is also published on the host, that LAN URL works
for phones on your own Wi-Fi without any tunnel.

The ingestion listener serves only `POST /ingest/overland`, `POST /ingest/owntracks` and
`GET /health`; every POST needs a valid per-device token. Recommended Cloudflare WAF hardening:
block non-`POST` methods and paths that do not start with `/ingest/` (this also blocks `/health`,
which is fine unless you want external probes), and add a rate limit.

Privacy: TLS terminates at Cloudflare's edge, so Cloudflare sees request metadata and payloads.
"Local-only" covers matching, tiles and storage, not the transport.

## 5. Consent and privacy

- **Get consent from every tracked person** for continuous location, speed and driving-event
  collection, mutual visibility, and trip retention. Agree how to pause (stop the logger /
  disable the shortcut) and how to delete history before you start.
- By default data stays on your HAOS box: raw points, trips, matched edges, events and places are in
  `/data/whereabouts.db`; local Valhalla, offline maps and road names stay local; addresses come from
  HA Zones and road names, not a geocoder.
- **Know what leaves the box when you opt in:**
  - Online maps (`map_mode: online` or `auto` without offline tiles) fetch style/tiles/glyphs from
    OpenFreeMap or your custom style URL in the browser.
  - Cloud region requests send **only the region ID** to the Worker; source downloads for building
    the region happen on GitHub Actions, not on your HAOS box.
  - Remote Valhalla sends trip geometry to the Valhalla endpoint you configure: by default only at
    trip end (1–2 requests per trip); live remote snapping is an explicit opt-in. The API key is
    stored locally with mode `0600` and never returned by the API.
  - Tunnel ingestion still goes through Cloudflare's edge as described in §4.
- The database and its backups reveal home address, routines and journeys. Restrict HA access, use
  MFA, and keep backups private. The DB is not encrypted; tokens are stored as unsalted SHA-256
  hashes of 256-bit random values (compared in constant time across all devices on each request).
- Do not commit `.env`, tokens, remote API keys, tunnel credentials or database files (see
  [`.gitignore`](.gitignore)).
- Check your legal obligations before tracking anyone outside your household.

## 6. Backups and maintenance

- The add-on's `/data` (including `whereabouts.db`, `-wal`, `-shm`, `whereabouts_settings.json` and
  `valhalla.json`) is what you must keep. Add-on backups default to `hot`, so DB files are copied
  while the add-on runs; for a guaranteed consistent copy, stop the add-on first (cold) or copy with
  `sqlite3 ... ".backup"`.
- **`/data/maps/` is excluded from add-on backups** by `backup_exclude: ["maps/*"]` in
  [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml). Downloaded/installed regional
  Valhalla archives and PMTiles can be large and are reproducible from the catalog, so backups stay
  small.
- If you still keep legacy `/share/valhalla/valhalla_tiles.tar` or `/share/roadtrack/gb.pmtiles`
  (`/share/whereabouts/gb.pmtiles`), a full HA backup that includes the `share` folder will archive
  those separately (~8–10 GB). Either accept the size, delete/move them after verifying 2.0, or take
  a partial backup that skips `share`.
- **Restore:** restore the Whereabouts add-on backup → start `whereabouts` → re-download any maps or
  local tiles you want from the UI (they are not in the backup). A backup that predates a device
  creation will not have that device; tokens cannot be recovered from the hash, so re-create the
  device and update the phone.
- **Maintenance:** hosted regions refresh monthly via the workflow schedule; local/manual tile
  archives can be refreshed every 3–6 months, then re-match older trips if desired. Watch free
  RAM/disk on the HAOS box.

## 7. Local checks (run before trusting a change)

```sh
cd addons/whereabouts
python -m pip install -r requirements.txt
python -m pip install pytest pytest-asyncio     # test-only deps, not in requirements.txt
python -m pytest                                # backend suite, no network, no HA
python -m tests.smoke_dual_listener             # both listeners + stub matcher, 127.0.0.1:18099/18125
python -m tests.smoke_real_matcher              # both listeners + real matcher, 127.0.0.1:19699/19725
cd frontend && npm ci && npm run build && cd ..  # tsc --noEmit && vite build -> dist/
# Docker build (from addons/whereabouts). On this PC Docker lives in WSL, so either
# run the same command in a WSL shell, or from Windows PowerShell:
#   wsl -d Ubuntu -- bash -lc 'cd <repo>/addons/whereabouts && docker build -t whereabouts:local .'
docker build -t whereabouts:local .
```

From the repository root, static checks for the legacy Phase 0 tooling and fixtures:

```sh
python -I tools/validate_phase0.py
```

This reports "all checks passed" with the optional `VALHALLA_BUILD_CONFIG` check skipped when
Valhalla is not installed. The smoke scripts print a JSON result and exit 0; they also print uvicorn
`asyncio.exceptions.CancelledError` tracebacks while tearing down, which are noise. They bind fixed
localhost ports, so stop a previous run if a port is taken.

The pytest suite covers the backend contracts, ingest/API, device lifecycle, matching (including
2.0 worldwide limits and unmatched trips), region catalog, Valhalla manager lifecycle, recovery and
HA integration. A local `docker build` of `addons/whereabouts` builds both the Node frontend stage and
the Valhalla-based runtime; with the default base image the container should boot both listeners
without tiles, answer `GET /health` with 200 on 8125, return 401 for an unauthenticated ingest POST,
and return 403 on 8099 for any non-Ingress peer (including a spoofed `X-Forwarded-For`). None of that
exercises HAOS, the tunnel, phones, aarch64 hardware or real tile archives.

## 8. Cloud build infrastructure (optional, for the repository owner)

The self-growing region flow is optional infrastructure you can deploy for your own fork:

- **Cloudflare Worker** (`cloud/worker/`): deploy per [`cloud/worker/README.md`](cloud/worker/README.md),
  set `GITHUB_REPO`, `CATALOG_URL` and rate limits in `wrangler.toml`, store `GITHUB_TOKEN` as a
  Worker secret, and put the Worker URL in the add-on's `worker_url` (and `/catalog` URL in
  `catalog_url` if you want the Worker-enriched catalog).
- **GitHub Actions** ([`.github/workflows/build-region.yml`](.github/workflows/build-region.yml)):
  builds requested regions on `repository_dispatch`, seeds `seed_popular` regions on workflow
  dispatch, and refreshes hosted regions monthly. Run
  `gh workflow run build-region.yml -f seed_popular=true` to pre-seed the 44 popular starter regions.
- **Large-region hosting:** GitHub Releases `.partNN` splitting works with no extra setup. For
  single-object hosting on Cloudflare R2 or Backblaze B2, configure the optional secrets/variable
  documented in [`cloud/worker/README.md`](cloud/worker/README.md).
- The bundled catalog is
  [`addons/whereabouts/backend/data/geofabrik_regions.json`](addons/whereabouts/backend/data/geofabrik_regions.json)
  (191 regions, read by [`addons/whereabouts/backend/regions_catalog.py`](addons/whereabouts/backend/regions_catalog.py));
  `tools/sync_allowed_regions.py` syncs the allowed region IDs into `cloud/worker/src/`.

## 9. Deployment checks (record results on the HAOS box; all currently unverified)

| Phase | Check | Target | Result |
|---|---|---|---|
| 0 | Add repository via `repository.yaml`, install `whereabouts` 2.0.0 on amd64/aarch64 | Install succeeds; add-on starts without `valhalla_gb` installed | |
| 0 | Cold boot with no tiles | Container boots; UI and ingestion work; Valhalla state `no_tiles` (no crash loop); GPS-only trip finishes `unmatched` | |
| 1 | Upgrade from RoadTrack 1.0.5 | Devices, tokens, trips and places preserved (`roadtrack.db` / `roadtrack_settings.json` / `/share` tile tar & `gb.pmtiles` detected and used) | |
| 1 | Built-in Valhalla with local tiles | Logs show tiles loaded and no tile build; loopback `/status` reports `has_tiles`; RSS under ~1.2 GB warm | |
| 1 | Map modes | Online OpenFreeMap loads instantly; offline region PMTiles downloads/extracts into `/data/maps/` and loads with no third-party tile requests | |
| 1 | Region request flow (opt-in) | Only region ID sent to Worker; status reaches ready in ~5–15 min; archive auto-downloads and is usable | |
| 1 | Whereabouts panel opens on desktop and in the HA iOS app | Relative asset URLs; Ingress guard intact | |
| 1 | Add device shows the token once | Token cannot be shown again; DB holds a hash; duplicate name refused | |
| 1 | Ingest with the phone's token over the tunnel | Accepted (`stored`/`valid` counts, plus `"result": "ok"` for Overland); wrong/absent token 401; queued offline batch replays | |
| 1 | Two real journeys | State machine starts/finalises trips; `trips`, `trip_edges`, `driving_events` filled; worldwide speed limits sane | |
| 1 | Local Valhalla unavailable / remote failure | Fixes still archived; trip ends `match_failed`; "Re-match Trip" recovers it | |
| 2 | Remote Valhalla | Trip-end-only is default (1–2 requests per trip); live remote snapping off unless explicitly enabled | |
| 2 | Live UI | WebSocket updates the snapped position, trail, bearing, speed, road and limit badge while driving | |
| 2 | Trip history and inspector | Cards (origin → destination, distance, duration, event counts), fit-to-route, dashed lead-in/out, Solid / Speed vs limit colouring, speed chart with limit line, road % breakdown, Re-match | |
| 2 | HA integration | MQTT Discovery entities appear when a broker is present; the four `whereabouts_*` events appear on the bus; your automation notifies | |
| 2 | Low-confidence match | Confidence below 0.6: no matched polyline stored, UI draws the raw path and badges "N% matched" | |
| 2 | Backup size | `/data/maps/` absent from add-on backup archive; DB and settings present and restorable | |

## 10. Phase 3 calibration worksheet

Target: road-matched mileage within 1–2 % of the car odometer across 5–10 mixed drives.

`Error % = (Whereabouts road miles − Odometer miles) ÷ Odometer miles × 100`

| # | Date | Driver / device | Route & road types | Odo start | Odo end | Odo Δ mi | Whereabouts road mi | Error % | Match conf. | Raw trace kept? | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | | | | | | | | | | | |
| 2 | | | | | | | | | | | |
| 3 | | | | | | | | | | | |
| 4 | | | | | | | | | | | |
| 5 | | | | | | | | | | | |
| 6 | | | | | | | | | | | |
| 7 | | | | | | | | | | | |
| 8 | | | | | | | | | | | |
| 9 | | | | | | | | | | | |
| 10 | | | | | | | | | | | |

### Tuning log (use "Re-match Trip" against the stored raw trace)

Configurable from the add-on options: dwell timeouts, speed tolerance, acceleration thresholds.
The Valhalla trace options (`gps_accuracy`, `search_radius`, `breakage_distance`,
`interpolation_distance`, `turn_penalty_factor`) are **not** add-on options — they are constants in
`MATCH_DEFAULTS` in [`addons/whereabouts/backend/runtime.py`](addons/whereabouts/backend/runtime.py),
so changing them means editing the file and rebuilding. Road distance is the sum of `edge.length`
over the matched edges; moving/stopped time comes from the stored Doppler speeds (below 0.45 m/s
counts as stopped, and the parked tail after the last moving fix is trimmed); speeding requires ≥5 s
of continuous excess; harsh braking and rapid acceleration use consecutive Doppler-speed deltas with
`1 <= dt <= 5 s` and accuracy ≤ 25 m, smoothed over up to 3 samples and merged within 5 s.

| Date | Trip IDs re-matched | Parameter changed (old → new) | Reason | Resulting error %, event counts, confidence |
|---|---|---|---|---|
| | | | | |
| | | | | |
| | | | | |

### iPhone battery log (one full week)

| Date | Device | Battery start % | Battery end % | Low Power Mode? | Logger mode / shortcut state | Fixes expected vs received | Notes |
|---|---|---|---|---|---|---|---|
| Mon | | | | | | | |
| Tue | | | | | | | |
| Wed | | | | | | | |
| Thu | | | | | | | |
| Fri | | | | | | | |
| Sat | | | | | | | |
| Sun | | | | | | | |

## 11. Still to verify

- Everything in §9 and §10; no HAOS, tunnel, phone or vehicle has been used for 2.0 yet.
- Built-in Valhalla startup time/RAM on 8 GB HAOS with a country-sized extract and on `aarch64`.
- The full cloud build round trip from the UI through the deployed Worker to GitHub Actions and back
  into automatic download, including >2 GiB `.partNN` reassembly and R2/B2 URLs.
- Whether the OwnTracks iOS build you install has the `HTTP Headers` field; fall back to Overland.
- How your backup setup treats the `share` folder (if legacy assets remain) and hot copies of a WAL
  database.

## 12. Add-on manifest notes (v2.0.0)

- **Repository metadata exists:** [`repository.yaml`](repository.yaml) is present at the root. Its
  `url` still contains the `OWNER` placeholder — set it to your GitHub account before adding the
  repository to HA or publishing.
- **Single manifest:** [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml) is version
  `2.0.0`, lists `arch: [amd64, aarch64]`, uses `startup: application`, `boot: auto`, declares
  `backup_exclude: ["maps/*"]`, reads the `share` map read-only, and builds both architectures from
  [`addons/whereabouts/build.yaml`](addons/whereabouts/build.yaml) (`ghcr.io/valhalla/valhalla-scripted:3.9.3`).
- **No ports for Valhalla:** built-in Valhalla binds only `127.0.0.1:8002` inside the container.
  Only `8125/tcp` is published to the host; UI port `8099` stays Ingress-only.
- **No Supervisor watchdog on the add-on itself:** a hung event loop is not restarted by the
  Supervisor, though the embedded Valhalla child process has its own internal watchdog.
- **Legacy `valhalla_gb`:** its manifest still exists for 1.x users and is marked deprecated in
  [`addons/valhalla_gb/DOCS.md`](addons/valhalla_gb/DOCS.md). It is not required for 2.0.
- **Ingestion is published to the LAN** by design (`8125/tcp: 8125`). It is token-only and exposes
  no read routes; firewall it if you do not want LAN clients posting directly.
