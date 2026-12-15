# Whereabouts frontend

Ingress-native MapLibre GL JS UI for the `whereabouts` Home Assistant add-on. It is
compiled with Vite + TypeScript and bundles **all** of its assets locally: the
Great Britain basemap comes from the add-on's own `gb.pmtiles`, every map label
is rasterised in the browser with the device's system fonts, and every sprite
icon is drawn on a canvas at runtime. No request ever leaves the Home Assistant
host (no CDN fonts, sprites, tiles or analytics).

## Build

```sh
npm ci
npm run build      # tsc --noEmit && vite build -> ./dist
```

`vite.config.ts` sets `base: "./"`, so `dist/index.html` references its assets
with relative URLs only. The built directory is what the add-on serves on the
Ingress UI port (8099); the backend serves it next to `gb.pmtiles`.

The build also emits `dist/sw.js` (a network-only service worker) and
`dist/manifest.webmanifest` so the UI can be installed from the HA iOS app.

> **Serving requirement:** PMTiles reads the archive with byte-range requests,
> so the backend's `GET gb.pmtiles` handler must support HTTP `Range` and return
> `206 Partial Content` with the requested bytes.

For local UI iteration: `npm run dev` (the dev server is only a convenience;
it does not proxy the backend, so API calls 404 until the add-on is running).

## Data contract used by the UI

All endpoints are relative (no leading `/`), resolved against the document base
so they work under any Home Assistant Ingress path. Timestamps are UTC Unix
seconds, IDs are integers, and JSON columns are already decoded by the backend.

| Method | Path | Shape |
| --- | --- | --- |
| GET | `api/live` | `{ devices: [deviceLive], places: [], units }` |
| WS | `ws` | same full snapshot on every message |
| GET | `api/trips?device_id=&date=YYYY-MM-DD` | `TripSummary[]` (UK calendar date) |
| GET | `api/trips/{id}` | `{ trip, edges, events, points }` (`points[].speed_limit_mph`) |
| POST | `api/trips/{id}/rematch` | re-runs Valhalla matching |
| GET | `gb.pmtiles` | local Protomaps Great Britain archive |
| POST | `api/devices` | `{ name }` -> `{ id, token }` (token shown once) |

Each live device carries the page-8 safe device dict plus `speed_limit_mph` and
`trail: [[lon, lat], ...]`. If the backend sends a single top-level `trail`
instead, the UI accepts that as well.

`TripSummary.road_summary_json` is a list of `{ road_name, length_m, percentage }`.
`lead_in_geojson` / `lead_out_geojson` are GeoJSON `LineString`s drawn as dashed
driveway connectors, and `matched_polyline6` is decoded at precision **6**.

## Features

- **Live Circle (default)** — full-screen GB vector map (light/dark), circular
  people avatars with battery and charging state, current zone with dwell
  ("Home · 7 hr") or the current road when outside a zone, dashed HA-zone rings, live road-snapped trail, bearing arrow,
  speed pill with current zone or road and posted speed-limit badge.
- **Trip History** — per-person selector, UK date picker with previous/next day,
  trip cards (origin → destination, road miles, duration, event counts).
- **Trip Inspector** — fits the matched route with dashed connectors, toggles
  `Solid` vs `Speed vs limit` colouring (green / amber / red using the status
  palette), clickable event markers, a canvas speed-over-time chart with the
  posted limit as a dashed reference line (plus a table view for accessibility),
  moving-vs-stopped and per-road breakdowns, and **Re-match Trip**.
- **First run / Add device** — when no phones are registered the UI opens the
  add-device flow, POSTs `api/devices`, and displays the ingestion token once
  with a copy button. The token is never stored client-side.
- Live updates arrive over the WebSocket at `ws`; the UI reconnects with
  backoff, falls back to polling `api/live` every 15s, and refreshes when the
  page becomes visible again.

## Local-only guarantees

- The style has **no `glyphs` URL**: MapLibre rasterises labels with the device's
  system fonts (TinySDF), so no glyph PBFs are fetched.
- There is **no sprite sheet**: shield, town-dot, one-way and POI icons are
  generated on a canvas at runtime.
- The MapLibre web worker is bundled as a local asset (no CDN worker).
- Person avatar images are only rendered for relative URLs (including HA's own
  `/api/...` paths); absolute/scheme URLs fall back to initials.
- API calls use a 15s timeout; the live WebSocket reconnects with backoff and
  the UI falls back to polling `api/live` rather than retrying forever silently.

## Layout

Mobile-first: the map fills the screen and a bottom sheet carries the Live or
History content (drag the grip to expand). From 900px wide the sheet docks as a
right-hand panel; the trip inspector becomes a centred modal.
