<h1 align="center">
  <img src="whereabouts.svg" alt="Whereabouts" width="376">
</h1>

Self-hosted, privacy-first family location and journey tracking for Home Assistant — a local-first Life360 alternative packaged as a single multi-architecture (`amd64` / `aarch64`) Home Assistant add-on with a FastAPI backend, MapLibre UI via Ingress, and built-in Valhalla map matching.

<p align="center">
  <a href="https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FMS2620%2Fwhereabouts"><img src="https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg" alt="Add Whereabouts to Home Assistant"></a>
</p>

<p align="center">
  <img src="screenshots/promo.webp" alt="Whereabouts 30-second demo: Alex drives across the live family map, arrives home, and a trip summary counts up 8.6 km, 11:46 moving, 44 km/h average and 60 km/h max" width="900">
</p>

**Guides, tips and troubleshooting:** [Whereabouts Wiki](https://github.com/MS2620/whereabouts/wiki)

## What Whereabouts is and what it does

Whereabouts turns GPS updates from your household's phones (**Overland** on iPhone, **OwnTracks** on iPhone or Android) into a live family map, road-snapped journey history, and driving analytics inside Home Assistant — keeping location history on your own server instead of selling or streaming it to third-party cloud platforms.

- **Live Family Map & Named Places:** See where each person is in real time, live vehicle/foot trails, battery and charging state, current street name, live speed, posted speed limit, and how long someone has been at a Home Assistant Zone (`Home`, `Office`, `Gym`, etc.).
- **Automatic Travel Mode Detection:** Automatically distinguishes **Driving**, **Cycling**, and **Walking** from speed and phone motion activity, hiding road speed-limit alerts when walking or riding a bike.
- **Road-Snapped Trip History & Driving Analytics:** Every completed drive is matched against real roads (via Valhalla) to compute true road distance, moving vs. stopped time, road-by-road mileage breakdown, a **Speed vs. Posted Limit** chart, and configurable speeding, harsh-braking, and rapid-acceleration events.
- **Online or Offline World Maps:** Start immediately with instant worldwide vector maps (**OpenFreeMap**, or your own custom MapLibre style JSON URL), or download offline regional **PMTiles** archives extracted right inside the add-on.
- **191-Region Catalog & Opt-In Cloud Builds:** Pick any country, US state, Canadian province, or UK region from the built-in Geofabrik catalog. Hosted regions download immediately; missing regions can be requested via the opt-in Cloudflare Worker + GitHub Actions builder (sending *only* the region ID) and become available for everyone afterward. Archives larger than 1.8 GiB are automatically split into verified `.partNN` Release chunks (with optional Cloudflare R2 / Backblaze B2 object storage).
- **Flexible Routing Modes (Local, Remote, or GPS-Only):**
  - **Local (Private):** Runs Valhalla inside the Whereabouts container (`127.0.0.1:8002`, no separate Valhalla add-on required) whenever tile data is installed.
  - **Remote (BYO API):** Bring your own external Valhalla URL and API key. Defaults to **trip-end matching only** (~1–2 requests per trip instead of continuous tracking, saving ~99% of API quota); live remote snapping is a separate opt-in.
  - **GPS Only:** Runs with zero Valhalla setup or tile storage — records clean GPS trips as `unmatched` so you can still inspect raw routes or run **Re-match Trip** later.
- **Home Assistant Integration:** Syncs `zone.*` states from Home Assistant, emits MQTT Discovery entities (`device_tracker` + road/trip sensors), and fires `whereabouts_*` events on the HA event bus for automations.

---

## Screenshots

> All screenshots below were captured from the live Whereabouts UI using synthetic demo routes and aliased people (`Alex`, `Sam`, `Jordan`).

| Live Map (Dark) | Live Map (Light) |
|---|---|
| ![Live Map Dark](screenshots/live-map-dark.png) | ![Live Map Light](screenshots/live-map-light.png) |

| Trip Inspector (Speed Chart, Road Breakdown & Events) | Maps & Routing (Offline Map and Local Road Matching) |
|---|---|
| ![Trip Inspector](screenshots/trip-inspector.png) | ![Maps and Routing](screenshots/maps-routing.png) |

<p align="center">
  <img src="screenshots/mobile-view.png" alt="Whereabouts mobile layout in dark mode showing live map and bottom people sheet" width="360">
</p>

---

## Quick Start (Home Assistant Installation)

Whereabouts 2.0 ships as a **single Home Assistant add-on** with pre-built multi-arch images (`amd64` and `aarch64`) published to GitHub Container Registry (`ghcr.io/ms2620/whereabouts-{arch}`) for fast installation — no local container compilation on your Home Assistant host and no separate Valhalla add-on required.

### Option A — Add Repository (Recommended)

1. In Home Assistant, go to **Settings → Apps (Add-ons) → Add-on Store → ⋮ (top right) → Repositories**.
2. Add:
   ```text
   https://github.com/MS2620/whereabouts
   ```
3. Reload the store, select **Whereabouts**, and click **Install**.
4. Click **Start** and **Open Web UI** (or tweak `units`, `server_threads`, or `max_cache_size_mb` in **Configuration** first). All day-to-day preferences and map downloads live inside the Web UI under **Settings** and **Maps & Routing** with no restart required.

### Option B — Local Add-on (`local_apps`)

For testing uncommitted modifications directly on HAOS, copy only [`addons/whereabouts/`](addons/whereabouts) into the Supervisor's `local_apps/whereabouts/` directory (`apps/local/whereabouts/` on newer Samba shares), excluding `frontend/node_modules`, `frontend/dist`, `__pycache__`, `.pytest_cache`, and any `.db` files (the Supervisor will build [`addons/whereabouts/Dockerfile`](addons/whereabouts/Dockerfile) locally on the host).

### In-App Settings & Add-on Configuration

Day-to-day preferences are configured directly inside the Whereabouts Web UI without restarting the add-on:
- **Settings (gear icon):** Switch display units (`imperial` mph/mi vs. `metric` km/h/km) live across the map, cards, and charts, and tune trip dwell delays and speeding/braking/acceleration thresholds.
- **Maps & Routing (globe icon):** Switch between online OpenFreeMap and offline regional PMTiles, download regional Valhalla tiles from the 191-region catalog, or configure a remote Valhalla server.

Home Assistant's add-on **Configuration** tab (`addons/whereabouts/config.yaml`) shows only the three core defaults by default (`units`, `server_threads`, `max_cache_size_mb`). Every schema field is optional (`?`), with advanced overrides and default values available under **Show unused optional configuration options** (documented with English descriptions via [`addons/whereabouts/translations/en.yaml`](addons/whereabouts/translations/en.yaml)):

| Option | Default | Allowed | Effect |
|---|---|---|---|
| `units` | `imperial` | `imperial`, `metric` | Default display units (`mph`/`mi` vs `km/h`/`km`), overridable live in UI **Settings**. Speed limits support exact km/h limits and worldwide 5 mph increments. |
| `server_threads` | `2` | `1–4` | Built-in Valhalla worker threads (host-level). |
| `max_cache_size_mb` | `512` | `256–2048` | Shared Valhalla memory tile-cache budget in MB (host-level). |
| `valhalla_mode` | `auto` *(optional)* | `auto`, `local`, `remote`, `off` | Routing/matching engine override. Leave unset (`auto`) to use UI **Maps & Routing** choices and local tiles automatically. |
| `map_mode` | `auto` *(optional)* | `auto`, `online`, `offline` | Visual basemap mode override, normally managed live in **Maps & Routing**. |
| `valhalla_url` | *(unset)* | string | Optional external Valhalla endpoint override. Leave unset to use built-in Valhalla or the URL configured in **Maps & Routing**. |
| `pmtiles_path` | `/share/whereabouts/gb.pmtiles` *(optional)* | string | Fallback/legacy offline PMTiles path (also checks `/share/roadtrack/gb.pmtiles`). Region maps downloaded via the UI live in `/data/maps/`. |
| `tiles_tar` | *(unset)* | string | Optional explicit Valhalla tile archive path. Leave unset to auto-detect `/data/maps/valhalla_tiles.tar`, then legacy `/share/valhalla/valhalla_tiles.tar`. |
| `catalog_url` | `https://github.com/MS2620/whereabouts/releases/download/catalog/regions.json` *(optional)* | string | Merged region catalog JSON URL (`regions.json`) for hosted community region builds. |
| `worker_url` | `https://whereabouts-region-relay.mauro-sousa97.workers.dev/` *(optional)* | string | Cloudflare Worker relay URL for requesting cloud builds of regions not yet in the catalog. Clear to disable cloud build requests. |
| `speed_tolerance_pct` | `10` *(optional)* | `0–25` | Default speeding percentage buffer (`observed > limit × (1 + pct/100) + mph`), overridable live in UI **Settings**. |
| `speed_tolerance_mph` | `2` *(optional)* | `0–10` | Default speeding flat mph buffer, overridable live in UI **Settings**. |
| `trip_dwell_seconds` | `180` *(optional)* | `60–600` | Default stationary seconds before finalising a trip outside an HA Zone, overridable live in UI **Settings**. |
| `zone_dwell_seconds` | `90` *(optional)* | `30–300` | Default stationary seconds inside a known HA Zone, overridable live in UI **Settings**. |
| `harsh_brake_mps2` | `-3.5` *(optional)* | `-8.0 to -1.5` | Default longitudinal deceleration threshold for harsh-braking events (~0.36 g), overridable live in UI **Settings**. |
| `rapid_accel_mps2` | `3.0` *(optional)* | `1.5–8.0` | Default longitudinal acceleration threshold for rapid-acceleration events (~0.31 g), overridable live in UI **Settings**. |

---

## Maps, Regions & Built-in Valhalla

Open **Maps & Routing** with the globe icon. You can use a worldwide online map while keeping road matching on your Home Assistant device.

- Under **Map display**, choose **Online** for worldwide OpenFreeMap coverage or **Offline** for street detail in one downloaded region. Tap the region name to change it.
- Under **Road matching**, choose **Local** for road names and speed limits on your device, **Remote** to use a trusted Valhalla server, or **GPS only** to record trips without matching. Remote matching sends trip locations to your server when each trip ends. Sending live positions is optional.
- To download a region, choose **Offline** or **Local** and search the 191-region catalog. Review what will be replaced before starting the download. When downloading road data, you can also opt into downloading the offline map.
- Open **Advanced settings** for a custom MapLibre style URL, manual Valhalla archive uploads, or storage and service details.

If road data is unavailable for download, **Request cloud build** sends only the region ID to the [build service](.github/workflows/build-region.yml). The download starts once the build finishes, usually in 5–15 minutes. Home Assistant backups exclude downloaded files in `/data/maps/`.

- **Built-in Valhalla lifecycle:** On startup, if a valid `valhalla_tiles.tar` is found, Whereabouts generates `/data/valhalla.json` and launches `valhalla_service` internally on `127.0.0.1:8002` with a health check and exponential-backoff watchdog. If no tiles exist yet, the container still boots cleanly in `no_tiles` state so the UI and GPS ingestion keep working. Never build large Valhalla tile extracts on an 8 GB HAOS host — pre-built extracts or GitHub Actions handle heavy compilation cleanly.

---

## Pairing Phones & Remote Ingestion

### 1. Register devices in the UI
1. Open **Whereabouts** from the Home Assistant sidebar (**Ingress**, port `8099`, protected by HA auth/MFA and only reachable from Ingress/loopback).
2. Click **Add another phone** (top bar) or **Manage devices** to create one device per phone.
3. Copy the **one-time token** immediately — only its SHA-256 hash is stored on the server.
4. Use **Manage devices → Replace token** to rotate a leaked/lost token (keeping trip history intact), or **Remove unused device** before fixes arrive.

### 2. Set up the app on the phone

**iPhone: Overland or OwnTracks.** Grant **Always Allow** location, **Precise Location**, and **Background App Refresh**.

| Setting | Overland | OwnTracks + CarPlay / Driving Shortcut |
|---|---|---|
| Logging mode | Continuous (`Automotive`) | Significant while parked; Move Mode while driving |
| Distance filter | 10–15 m (5 m in towns) | `locatorDisplacement`: 20–25 m |
| Time interval | 3–5 s while moving | `locatorInterval`: 10–15 s |
| Upload interval | 15 s batch while driving | Immediate HTTP POST |
| Endpoint | `https://<ingest-host>/ingest/overland` | Mode `HTTP`, URL `https://<ingest-host>/ingest/owntracks` |
| Auth | The token as the Access Token | **Authentication** and **Password** switched on: any UserID, the token as the password |

**Android: OwnTracks.**

1. Install [OwnTracks](https://play.google.com/store/apps/details?id=org.owntracks.android). When it asks, allow location **all the time** and notifications.
2. Open **☰ → Preferences → Connection**. Set **Mode** to `HTTP`, **URL** to `https://<ingest-host>/ingest/owntracks`, **Username** to anything, and **Password** to the token.
3. On the map, tap the monitoring button at the top and choose **Move**. It records drives in detail, but uses more battery. The default, **Significant Changes**, saves battery but can miss trips.
4. Check **☰ → Status**. `Response 200` means it works; `HTTP code 401` means the token is wrong.

OwnTracks on Android doesn't report whether you are walking, cycling, or driving, so walks are not recorded as trips and bike rides count as drives.

Any other logger that sends one of these two formats can sign in with the header `Authorization: Bearer <token>`, or with the token as the password of HTTP Basic authentication.

### 3. Remote 4G/5G ingestion (Cloudflare Tunnel)

Port `8125/tcp` is the dedicated token-authenticated ingestion listener (`POST /ingest/overland`, `POST /ingest/owntracks`, `GET /health`). Never expose Ingress (`8099`) through a tunnel.

With the Home Assistant `cloudflared` add-on:
```yaml
additional_hosts:
  - hostname: track-ingest.yourdomain.com
    service: http://3047fb19-whereabouts:8125
```
`3047fb19-whereabouts` is the app's hostname when installed as in Option A; a local add-on (Option B) is `local-whereabouts`. If yours differs, use the **Hostname** shown on the app's info page in Home Assistant. Use `http://<haos-lan-ip>:8125` if cloudflared runs with `host_network` or on another machine.

As recommended WAF hardening on Cloudflare, block non-`POST` methods and paths outside `/ingest/`.

---

## Home Assistant Integration

- **HA Zones:** Synced from Home Assistant `zone.*` states at startup and every 5 minutes (keeping existing places on HA outages).
- **MQTT Discovery (`mqtt:want`):** When Mosquitto/MQTT is configured in HA, Whereabouts publishes:
  - `device_tracker.whereabouts_<device>`
  - `sensor.whereabouts_<device>_current_road`
  - `sensor.whereabouts_<device>_last_trip`
  *(Example: a device named `Alex's iPhone` maps to `whereabouts_alex_s_iphone`.)*
- **Home Assistant Event Bus:** Emits `whereabouts_trip_started`, `whereabouts_trip_ended`, `whereabouts_place_entered`, and `whereabouts_place_exited` via `homeassistant_api` for your automations and notifications.

---

## Privacy, Consent & Backups

- **Consent:** Obtain explicit consent from every tracked household member and agree on how tracking is paused or history removed before pairing phones.
- **Local by default:** Raw fixes, trips, matched road segments, driving events, and HA places reside in `/data/whereabouts.db` (SQLite WAL). Remote Valhalla API keys stay in `/data/whereabouts_settings.json` (mode `0600`) and are never returned to the frontend.
- **Opt-in network calls:** Online OpenFreeMap tiles/styles run directly from the browser; cloud region build requests send only the region ID to the Worker; remote Valhalla only sends trip geometry when explicitly selected (defaulting to trip-end matching only).
- **Small backups:** [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml) sets `backup_exclude: ["maps/*"]`, so downloaded regional maps are omitted from HA add-on backups while your database and settings remain protected and restorable.

---

## Upgrading from RoadTrack 1.x

Whereabouts 2.0 is backwards-compatible with RoadTrack 1.0.5 data files when upgrading on the same `/data` and `/share` mounts:
1. If `/data/whereabouts.db` or `/data/whereabouts_settings.json` do not exist yet, startup automatically detects legacy `/data/roadtrack.db` and `/data/roadtrack_settings.json`, preserving all devices, tokens, trips, and places.
2. Existing manual assets at `/share/valhalla/valhalla_tiles.tar` and `/share/roadtrack/gb.pmtiles` are detected automatically.
3. Update any Home Assistant automations from `roadtrack_*` entities/events to `whereabouts_*`.
4. If you previously set `valhalla_url: http://local-valhalla-gb:8002`, clear it (leave blank) and uninstall the legacy `valhalla_gb` add-on once verified — [`addons/valhalla_gb/DOCS.md`](addons/valhalla_gb/DOCS.md) is retained only for 1.x deprecation notices.

---

## Development & Contributing

Contributions are welcome! Here is everything needed to hack on the backend, frontend, region tooling, or Cloudflare Worker locally.

### Repository Layout

| Path | Purpose |
|---|---|
| [`repository.yaml`](repository.yaml) | Home Assistant Community Add-on Store repository descriptor (`Whereabouts`). |
| [`addons/whereabouts/`](addons/whereabouts) | Unified Home Assistant add-on (`config.yaml`, `build.yaml`, `Dockerfile`, `run.sh`, Python backend & TypeScript frontend). See [`addons/whereabouts/README.md`](addons/whereabouts/README.md). |
| [`addons/whereabouts/backend/`](addons/whereabouts/backend) | FastAPI dual-listener backend (`ui_api.py` on 8099, `ingest_api.py` on 8125), SQLAlchemy/Alembic SQLite store, trip state machine, Valhalla client & subprocess manager, map manager, HA/MQTT sync. |
| [`addons/whereabouts/frontend/`](addons/whereabouts/frontend) | Zero-framework TypeScript + MapLibre GL + `pmtiles` SPA bundled via Vite (`base: "./"` for Ingress). See [`addons/whereabouts/frontend/README.md`](addons/whereabouts/frontend/README.md). |
| [`cloud/worker/`](cloud/worker) | Cloudflare Worker region catalog & rate-limited dispatch relay (`src/index.js`, `wrangler.toml`, `src/allowed_regions.json`). See [`cloud/worker/README.md`](cloud/worker/README.md). |
| [`.github/workflows/build-addon.yml`](.github/workflows/build-addon.yml) | Runs tests/checks on push/PR and builds multi-arch GHCR images (`amd64`, `aarch64`) on `v*` tags or `workflow_dispatch`. |
| [`.github/workflows/build-region.yml`](.github/workflows/build-region.yml) | Builds regional Valhalla archives from Geofabrik PBFs and merges `regions.json` into the `catalog` GitHub Release. |
| [`tools/`](tools) | Catalog sync script (`sync_allowed_regions.py`), CI build script (`ci/build_and_publish_region.py`), PowerShell/WSL manual tile tooling, and Phase 0 validation (`validate_phase0.py`). See [`tools/README.md`](tools/README.md). |
| `screenshots/` | Showcase PNGs and the 30-second animated demo (`promo.webp`), rendered with synthetic aliased demo data (and the `whereabouts.svg` logo in the repo root). |
| [`addons/valhalla_gb/`](addons/valhalla_gb) | Retired 1.x companion add-on, no longer offered in the store (see [`addons/valhalla_gb/DOCS.md`](addons/valhalla_gb/DOCS.md)). |

### Running Locally for Development

**1. Backend (Python 3.12+)**

```sh
cd addons/whereabouts
python -m pip install -r requirements.txt
python -m pip install pytest pytest-asyncio pyyaml
```

To run the backend directly on your workstation without Home Assistant Supervisor or local Valhalla installed:

```sh
export WHEREABOUTS_DATA_DIR=/tmp/whereabouts-dev
export WHEREABOUTS_DB=/tmp/whereabouts-dev/whereabouts.db
export WHEREABOUTS_ENFORCE_INGRESS_GUARD=0
export WHEREABOUTS_DISABLE_VALHALLA_PROC=1
export WHEREABOUTS_STATIC_DIR="$(pwd)/frontend/dist"
# Optional deterministic fakes instead of live HA / Valhalla:
export WHEREABOUTS_MATCHING_MODULE=tests.fakes.fakematching
export WHEREABOUTS_HA_MODULE=tests.fakes.fakeha

python -m backend.main
```

*(On Windows PowerShell, set the same variables via `$env:WHEREABOUTS_... = "..."` before running `python -m backend.main`.)*

**2. Frontend (Node 22+)**

```sh
cd addons/whereabouts/frontend
npm ci
npm run build        # runs `tsc --noEmit && vite build` -> frontend/dist/
# Or run Vite dev server while backend listens on 8099:
npm run dev
```

### Tests & Verification Suite

Run these locally before opening a pull request (matching [`.github/workflows/build-addon.yml`](.github/workflows/build-addon.yml)):

```sh
# 1. Full backend test suite (no network or HA needed)
cd addons/whereabouts
python -m pytest

# 2. Optional end-to-end smoke scripts (bind ports 18099/18125 and 19699/19725)
python -m tests.smoke_dual_listener
python -m tests.smoke_real_matcher

# 3. Frontend type-check & bundle
cd frontend && npm ci && npm run build && cd ../..

# 4. Catalog sync, syntax & Phase 0 checks (from repo root)
python tools/sync_allowed_regions.py --check
node --check cloud/worker/src/index.js
python -m py_compile tools/ci/build_and_publish_region.py
python -I tools/validate_phase0.py
```

**Local Docker build:**

```sh
cd addons/whereabouts
docker build -t whereabouts:local .
```

### Region Catalog & Worker Changes

- The 191 supported extracts live in [`addons/whereabouts/backend/data/geofabrik_regions.json`](addons/whereabouts/backend/data/geofabrik_regions.json) (loaded by [`addons/whereabouts/backend/regions_catalog.py`](addons/whereabouts/backend/regions_catalog.py)).
- After editing that file, regenerate the Cloudflare Worker allow-list before committing:
  ```sh
  python tools/sync_allowed_regions.py
  ```
  CI runs `python tools/sync_allowed_regions.py --check` and fails if they drift.
- Worker deployment, KV rate limiting, and optional R2/B2 >2 GB storage setup are documented in [`cloud/worker/README.md`](cloud/worker/README.md).

### Publishing Pre-Built GHCR Images

1. Bump `version` in [`addons/whereabouts/config.yaml`](addons/whereabouts/config.yaml) (for example `2.0.1`) and push to `main`.
2. Push a matching Git tag (e.g. `git tag v2.0.1 && git push --tags`) or manually trigger **Actions → Build add-on**.
3. The `publish-addon` job builds `linux/amd64` and `linux/arm64` images and pushes `ghcr.io/<owner>/whereabouts-amd64:<version>` + `ghcr.io/<owner>/whereabouts-aarch64:<version>` (plus `:latest`).
4. For first-time setup on a fork, make both `whereabouts-amd64` and `whereabouts-aarch64` **Public** under **GitHub Packages** so Home Assistant installs can pull them without authentication.

### Pull Request Checklist

- Backend tests pass (`python -m pytest` inside `addons/whereabouts`).
- Frontend builds cleanly with zero TypeScript errors (`npm run build`).
- If `geofabrik_regions.json` changed, `python tools/sync_allowed_regions.py --check` passes.
- Relative asset/fetch URLs in `frontend/` work unchanged under a Home Assistant Ingress subpath (no leading `/` API calls).
- No real locations, hostnames, bearer tokens, API keys, or `.db` files included in commits or screenshots.

---

## License

Whereabouts is released under the MIT License — see [LICENSE](LICENSE).
