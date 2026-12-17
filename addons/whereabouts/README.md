<h1 align="center">
  <img src="https://raw.githubusercontent.com/MS2620/whereabouts/main/whereabouts.svg" alt="Whereabouts" width="376">
</h1>

FastAPI backend, trip state machine, Valhalla map-matching client and MapLibre UI for Home
Assistant OS, served through HA Ingress. Operator setup (installing, pairing phones, tunnel,
backups) lives in the [repository README](https://github.com/MS2620/whereabouts#readme); this file documents the add-on itself.

<p align="center">
  <img src="https://raw.githubusercontent.com/MS2620/whereabouts/main/screenshots/promo.webp" alt="Whereabouts 30-second demo: Alex drives across the live family map, arrives home, and a trip summary shows 8.6 km, 11:46 moving, 44 km/h average and 60 km/h max" width="900">
</p>

Guides, tips and troubleshooting: [Whereabouts Wiki](https://github.com/MS2620/whereabouts/wiki)

## Layout

```
addons/whereabouts/
├── config.yaml            # HA add-on manifest (ingress 8099, published 8125, options)
├── Dockerfile             # Node stage builds frontend/dist, then Python backend on the HA base
├── run.sh                 # entrypoint -> python3 -m backend.main
├── requirements.txt       # runtime deps only (tests need pytest + pytest-asyncio separately)
├── backend/
│   ├── main.py            # two uvicorn listeners + finalisation worker, signal handling
│   ├── config.py          # /data/options.json parsing, env overrides, range clamping
│   ├── models.py          # SQLAlchemy models for the plan's schema
│   ├── db.py              # async engine, WAL pragmas, Alembic runner
│   ├── migrations/        # Alembic (0001_initial)
│   ├── security.py        # 256-bit token generation, SHA-256 hash, constant-time compare
│   ├── parsers.py         # Overland GeoJSON / OwnTracks normalisation
│   ├── prefilter.py       # accuracy gate, teleport guard, parked starburst suppression
│   ├── state_machine.py   # PARKED/MOVING/DWELL_PENDING/FINALISING
│   ├── pipeline.py        # ingest -> persist -> transitions -> live matching -> HA
│   ├── store.py           # queries and serialisers (token hashes never leave the DB layer)
│   ├── runtime.py         # shared engine/sessions, WebSocket fan-out, zone sync, MATCH_DEFAULTS
│   ├── worker.py          # trip finalisation queue (trim, full match, counters)
│   ├── recovery.py        # restart recovery: requeue finalising, close stale active trips
│   ├── ingest_api.py      # 8125: POST /ingest/{overland,owntracks}, GET /health
│   ├── ui_api.py          # 8099: Ingress guard, live, ws, trips, devices, gb.pmtiles, static
│   ├── matching.py        # live_match()/match_trip() against Valhalla
│   ├── ha.py              # fetch_zones()/publish_device()/fire_event() (Core API + MQTT)
│   ├── integration.py     # lazy adapters, swappable via WHEREABOUTS_*_MODULE
│   └── provision.py       # optional CLI to create a device from the add-on log
├── frontend/              # Vite + TypeScript + MapLibre (base: "./"), assets fully local
└── tests/                 # pytest suite, fakes, two dual-listener smoke scripts
```

## Contracts

- Timestamps are **UTC Unix seconds (ints)**, ids are ints, JSON columns are decoded before
  serialisation.
- `backend.matching` (called through `backend.integration.MatchingClient`):
  - `live_match(points, options) -> dict` with `last_snapped_lat/lon`, `last_bearing`,
    `last_road_name`, `speed_limit_mph`, `trail` (`[[lon, lat], ...]`).
  - `match_trip(points, options) -> {"trip", "edges", "events", "points"}`; `points` preserves the
    input order and adds `speed_limit_mph`, which the worker stores on `raw_points` for the
    speed-vs-limit chart.
  - Errors raise. The worker marks a trip `match_failed`, releases the device to `PARKED`, and the
    UI's Re-match retries it.
- `backend.ha` (through `HaClient`): `fetch_zones()` returns `None` when HA is unreachable and `[]`
  when HA answered with no zones, so an outage never deletes stored places. `publish_device()` and
  `fire_event()` are best-effort and never break ingestion.

## Ingestion and trip pipeline (as implemented)

1. Both parsers produce points with `ts_utc, lat, lon, accuracy_m, speed_mps, bearing_deg,
   altitude_m, activity, battery_pct, is_charging`. Overland `speed = -1` and OwnTracks `vel < 0`
   become "unknown", not "stopped". OwnTracks on Android leaves out a `vel` of zero, which counts as
   stopped in Move mode only, and repeats its last fix in a ping every 15 minutes: that ping becomes
   fixes of a phone standing still, so a trip ends and "last seen" stays current.
2. `prefilter`: drop accuracy > 50 m, implied speed > 61 m/s (teleport; needs two agreeing fixes),
   timestamps > 15 min in the future, and < 30 m wandering while parked and slow. Rejected points
   are still stored with `is_valid = 0` and a `reject_reason`.
3. Duplicate timestamps are dropped per batch and against the DB, so an over-eager logger retry is
   harmless.
4. State machine: `PARKED → MOVING` at > 80 m displacement plus > 2 m/s (or automotive activity),
   or > 80 m within a minute at > 4.5 m/s, for phones that report every few seconds;
   `MOVING → DWELL_PENDING` after > 45 s below 0.8 m/s; back to `MOVING` on > 50 m or > 2 m/s;
   `DWELL_PENDING → FINALISING` after `trip_dwell_seconds` (`zone_dwell_seconds` inside an HA
   Zone). Trip start is backdated up to 60 s to the parked anchors.
5. While `MOVING`, live matching runs at most every 3 s over the last 20 valid fixes.
6. Finalisation trims the parked tail, matches the full trace, writes edges, events, counters,
   per-point limits, flips the device to `PARKED`, publishes MQTT state and fires
   `whereabouts_trip_ended`.
7. Delayed/offline batches are archived and replayed in order, but never rewind the live position,
   place, battery or dwell anchor.
8. On startup, `finalising` trips are requeued and active trips with no fix for 6 h are closed.

## HTTP surface

UI listener (8099, behind Ingress):

The listener answers only requests whose **TCP peer** is Home Assistant Ingress (`172.30.32.2`) or
loopback. 8099 is not a published host port, and this source allow-list is what stops another
container on the Supervisor network from bypassing HA authentication; `X-Forwarded-For` is not
trusted (`proxy_headers=False`). Override with `WHEREABOUTS_INGRESS_TRUSTED_IPS`
(comma-separated; empty disables the check) or `WHEREABOUTS_ENFORCE_INGRESS_GUARD=0` for a non-HAOS
local run. `X-Ingress-Path` is stripped for both HTTP and WebSocket upgrades.

| Method | Path | Notes |
|---|---|---|
| GET | `api/live` | `{devices:[safe device + speed_limit_mph + trail], places, units}` |
| WS | `ws` | full snapshot on connect and on every change |
| GET | `api/trips?device_id=&date=YYYY-MM-DD` | UK local date (`Europe/London`, DST-aware); no date = latest 200 per device |
| GET | `api/trips/{id}` | `{trip, edges, events, points}`; falls back to the raw cleaned path when no matched polyline was stored |
| POST | `api/trips/{id}/rematch` | re-runs matching **in the request** (can take seconds); returns the refreshed detail |
| POST | `api/devices` | `{name}` -> `{id, token}`; token shown exactly once; 409 on duplicate name |
| POST | `api/devices/{id}/rotate-token` | `{id, token}` (same shape as create); old token stops working immediately; trip history is kept; 404 if the device is gone |
| DELETE | `api/devices/{id}` | `204`; removes a device that has never recorded data and its token; `409` if any data exists; `404` if already gone |
| GET | `gb.pmtiles` | static archive with HTTP Range (`206`/`416`); 404 when not installed |

The UI exposes these under **Manage devices** (replace a lost token; remove a never-used device);
there is no read endpoint for raw points outside a trip.

Ingestion listener (8125, published to the host): `POST /ingest/overland`, `POST /ingest/owntracks`
(per-device token, compared in constant time against every stored hash), `GET /health`. The token
comes as `Authorization: Bearer`, or as the password of HTTP Basic with any username, because
OwnTracks on Android knows no other way. No UI or read endpoints exist here, and no ingest routes
exist on 8099.

A successful POST to `/ingest/overland` returns
`{result: "ok", stored, valid, rejected, trips_started, trips_finished}`; without that `"ok"`
Overland never deletes the batch. `/ingest/owntracks` returns `[]`, the list of messages OwnTracks
expects, also for messages of no use here: anything but a 2xx blocks the phone's queue.

## Local development

From `addons/whereabouts`:

```sh
python -m pip install -r requirements.txt
python -m pip install pytest pytest-asyncio   # only for the tests
python -m pytest                              # fakes for matcher/HA, temp DB, no network
python -m tests.smoke_dual_listener           # both listeners, synthetic trip, stub matcher
python -m tests.smoke_real_matcher            # both listeners, real backend.matching, stub Valhalla
```

Both smoke scripts boot real uvicorn sockets on fixed loopback ports (`18099/18125` and
`19699/19725`), print a JSON summary and exit 0; uvicorn prints cancellation tracebacks during
teardown that can be ignored.

Environment overrides (all optional, defaults match HA):

| Variable | Default | Purpose |
|---|---|---|
| `WHEREABOUTS_DATA_DIR` | `/data` | Data root |
| `WHEREABOUTS_DB` | `$DATA/whereabouts.db` | Database path |
| `WHEREABOUTS_OPTIONS` | `/data/options.json` if present | Options file |
| `WHEREABOUTS_STATIC_DIR` | `<add-on>/static`, i.e. `/app/static` in the image | Built UI |
| `WHEREABOUTS_PMTILES_PATH` / `WHEREABOUTS_VALHALLA_URL` / `WHEREABOUTS_UNITS` | as `config.yaml` | Per-option env overrides |
| `WHEREABOUTS_UI_PORT` / `WHEREABOUTS_INGEST_PORT` / `WHEREABOUTS_HOST` | `8099` / `8125` / `0.0.0.0` | Listener binding |
| `WHEREABOUTS_INGRESS_TRUSTED_IPS` / `WHEREABOUTS_ENFORCE_INGRESS_GUARD` | see above | UI source guard |
| `WHEREABOUTS_MATCHING_MODULE` / `WHEREABOUTS_HA_MODULE` | `backend.matching` / `backend.ha` | Swap adapters (tests use `tests.fakes.*`) |
| `WHEREABOUTS_HA_URL` / `WHEREABOUTS_SUPERVISOR_URL` | `http://supervisor/core` | Core API proxy / Supervisor root |
| `WHEREABOUTS_MQTT_DISCOVERY_PREFIX` | `homeassistant` | MQTT Discovery prefix |

`SUPERVISOR_TOKEN` (injected by the Supervisor) is what enables zone sync, events and MQTT; without
it those calls are skipped and everything else still works.

`tests/test_matching_contract.py` drives the real matcher through its `http_transport` option, so no
Valhalla is needed; `tests/test_matching_valhalla.py` replays captured 3.9.3 responses.

For a local run without Docker, build the UI first (`cd frontend && npm ci && npm run build`) so
`WHEREABOUTS_STATIC_DIR` has an `index.html`; otherwise `GET /` returns a JSON notice instead of the
app.

### Matcher tuning defaults

`backend.matching` treats every tuning key as optional: `_opt()` returns the default when the key is
absent and `_as_int()`/`_as_float()` fall back rather than raising. `Runtime.MATCH_DEFAULTS`
(`live_points`, `trail_limit`, `chunk_points`, `chunk_overlap`, `single_chunk_points`,
`gps_accuracy`, `search_radius`, `breakage_distance`, `interpolation_distance`,
`turn_penalty_factor`) is still merged in and sent explicitly on every call, so both the values and
the wire request are pinned in one place; `tests/test_matching_valhalla.py` covers calling without
them. They are not exposed as add-on options.

`python -m backend.provision <name>` creates a device (only when the devices table is empty) and
logs its token once — useful during local testing, not on HAOS, because that writes a live bearer
token into the add-on log (visible to anyone who can read logs or a log-based backup).
