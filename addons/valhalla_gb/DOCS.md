> **Deprecated (Whereabouts 2.0+):** Whereabouts 2.0 (formerly RoadTrack) merges
> Valhalla into the unified `whereabouts` add-on, so this standalone
> `valhalla_gb` add-on is **no longer needed for v2.0+**. The built-in Valhalla
> matcher ships in the `whereabouts` image itself, sharing the same pre-built
> `/share/valhalla/valhalla_tiles.tar`. Install the main `whereabouts` add-on
> and stop/remove `valhalla_gb`; removing it will not affect your existing
> configuration or your tiles. This documentation is retained only for users
> still on RoadTrack 1.x.
>
> The app store no longer offers it: its `config.yaml` is now named
> `legacy-config.yaml`. To install it as a local app anyway, copy this folder
> and change that name back.

# Valhalla GB Map Matcher

Local Valhalla map-matching (Meili HMM) service for Great Britain, used by the
`whereabouts` add-on. It serves a **pre-built** `valhalla_tiles.tar` from
`/share/valhalla/` through mmap and never builds tiles on Home Assistant OS.

## Prerequisites

1. A `valhalla_tiles.tar` (Great Britain, built with
   `ghcr.io/valhalla/valhalla-scripted:3.9.3`) placed at
   `/share/valhalla/valhalla_tiles.tar` (~5-7 GiB). Build it on a PC with
   `tools/build_gb_tiles.ps1`; see `tools/README.md`.
2. The `share` folder must be readable by the add-on. The add-on mounts it
   read-only on purpose.

## Options

| Option | Default | Meaning |
|---|---|---|
| `tiles_tar` | `/share/valhalla/valhalla_tiles.tar` | Absolute path to the pre-built tile archive |
| `server_threads` | `2` | Valhalla worker threads per stage (1-4) |
| `max_cache_size_mb` | `512` | Shared tile cache budget in MiB (256-2048) |

The runtime configuration is generated at container start and includes:

* `mjolnir.tile_extract` only (no `tile_dir`, so the tar is the only source)
* `mjolnir.global_synchronized_cache: true` so the cache budget is shared by
  all workers instead of multiplied per thread
* `service_limits.trace.max_shape: 16000` and
  `service_limits.trace.max_distance: 500000`
* `meili.default.search_radius: 50` and `breakage_distance: 2000`
* `loki.actions` restricted to `trace_attributes`, `trace_route`, `locate`,
  `status`

## Network

There is deliberately **no `ports:` block**. The service is reachable only on
the Supervisor internal network at `http://local-valhalla-gb:8002`; it is never
exposed to the LAN or the internet. The health watchdog polls
`http://[HOST]:[PORT:8002]/status`.

## Verify

From the Home Assistant SSH add-on (replace the container name if your slug
differs):

```sh
docker exec addon_local_valhalla_gb curl -fsS http://127.0.0.1:8002/status
docker exec addon_local_valhalla_gb sh -c \
  'curl -sS -X POST -H "Content-Type: application/json" \
   --data-binary @/share/valhalla/smoke/trace_attributes_sample.json \
   http://127.0.0.1:8002/trace_attributes'
```

`GET /status` returns the short form. To confirm the extract actually loaded,
ask for the verbose form with a POST body (Valhalla 3.9.x ignores
`?verbose=true` on GET):

```sh
docker exec addon_local_valhalla_gb curl -sS \
  -X POST -H 'Content-Type: application/json' -d '{"verbose":true}' \
  http://127.0.0.1:8002/status
```

`has_tiles` must be `true` there; `tileset_last_modified` should match the tar
you copied. The smoke scripts below use this automatically.

The request JSON only needs to be readable where the command runs; copy it to
the HAOS host (e.g. `/share/valhalla/smoke/`) if you run the curl command from
the SSH add-on. For a full pass/fail check use `tools/smoke_test_valhalla.ps1`
(PC / Docker access) or `tools/smoke_test_valhalla.sh --docker-exec
addon_local_valhalla_gb` (streams the request and validator into the container).

Phase 0 targets: add-on RAM under 1.2 GB and a sample `/trace_attributes`
response under 150 ms on the HAOS host. See `tools/README.md` for the memory
check command and interpretation of latency on non-HAOS machines.

Before installing on HAOS you can exercise the image on the asset builder PC
with `pwsh -File tools/test_container.ps1`. It uses a synthetic 19-node extract
instead of the Great Britain PBF, starts the container with a read-only
`/share` and no published ports, and checks startup, `/status`,
`/trace_attributes` and RSS. On a PC whose Docker lives inside WSL it finds
the engine itself; no `docker.exe` on the Windows PATH is required.

## Single-position road lookup (`/locate`)

Available from 1.0.1, on the same internal-only endpoint. It returns the roads
near one position, using only the local tiles:

```json
{"locations": [{"lat": 57.6502824, "lon": -3.3133234, "search_cutoff": 45}],
 "costing": "auto", "verbose": true}
```

The response is an array with one entry per location (checked on 3.9.3):

* `[i].edges[].edge_info.names` - road names, e.g. `["A96", "Alexandra Road"]`;
  `[]` for an unnamed road
* `[i].edges[].distance` - distance from the input to the road in **metres**;
  `units` has no effect
* `[i].edges[].edge_info.speed_limit` - km/h, `0` when unknown
* `[i].edges[].edge.classification.classification` - e.g. `trunk`

`names` and `distance` are only present with `"verbose": true`. The same road
usually appears more than once (each direction, and each edge at a junction).

Always set `search_cutoff` (metres). Without it Valhalla snaps to roads many
kilometres away; `radius` alone does not prevent that. With no road inside the
cutoff the reply is still HTTP 200, with `"edges": []`.

## Troubleshooting

* **`tiles_tar not found`** - copy the archive to `/share/valhalla/` first.
* **`Tile extract contained no usable tiles`** - the archive is truncated or
  not a `valhalla_build_extract` tar; re-copy and compare the SHA-256.
* **Config validation fails at start** - inspect `/data/valhalla.json`; it is
  regenerated on every start.
* **Watchdog restarts** - confirm `GET /status` answers inside the container;
  if the base image has no `curl` the healthcheck fails (the pinned 3.9.3 image
  includes it).
