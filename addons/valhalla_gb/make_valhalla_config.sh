#!/usr/bin/env bash
# Prints the lean Valhalla runtime configuration for the valhalla_gb add-on.
#
# The add-on runs against a pre-built Great Britain tile extract (mmap/read
# only); it must never build tiles.  Every non-essential data source (tile_dir,
# admin db, timezone db, landmarks, transit, traffic, elevation) is blanked so
# Valhalla only reads the tar extract and reports missing add-ons as warnings
# instead of trying to touch paths that do not exist in the container.
#
# Inputs (environment):
#   TILES_TAR        absolute path to valhalla_tiles.tar inside the container
#   SERVER_THREADS   number of worker threads per Valhalla stage (1-4)
#   MAX_CACHE_BYTES  tile cache budget in bytes (256 MiB - 2 GiB)
#   LISTEN           ZMQ listen endpoint (default tcp://0.0.0.0:8002)
#   VALHALLA_BUILD_CONFIG  override for tests (default: valhalla_build_config)
set -euo pipefail

TILES_TAR="${TILES_TAR:-/share/valhalla/valhalla_tiles.tar}"
SERVER_THREADS="${SERVER_THREADS:-2}"
MAX_CACHE_BYTES="${MAX_CACHE_BYTES:-536870912}"
LISTEN="${LISTEN:-tcp://0.0.0.0:8002}"
CONFIG_BIN="${VALHALLA_BUILD_CONFIG:-valhalla_build_config}"

die() { printf 'make_valhalla_config: %s\n' "$*" >&2; exit 2; }

case "${TILES_TAR}" in
  /*) ;;
  *) die "TILES_TAR must be an absolute path (got: ${TILES_TAR})" ;;
esac
case "${SERVER_THREADS}" in
  ''|*[!0-9]*) die "SERVER_THREADS must be an integer (got: ${SERVER_THREADS})" ;;
esac
[ "${SERVER_THREADS}" -ge 1 ] && [ "${SERVER_THREADS}" -le 4 ] \
  || die "SERVER_THREADS must be between 1 and 4 (got: ${SERVER_THREADS})"
case "${MAX_CACHE_BYTES}" in
  ''|*[!0-9]*) die "MAX_CACHE_BYTES must be an integer (got: ${MAX_CACHE_BYTES})" ;;
esac
[ "${MAX_CACHE_BYTES}" -ge 268435456 ] && [ "${MAX_CACHE_BYTES}" -le 2147483648 ] \
  || die "MAX_CACHE_BYTES must be between 268435456 and 2147483648 (got: ${MAX_CACHE_BYTES})"
case "${LISTEN}" in
  tcp://*) ;;
  *) die "LISTEN must be a tcp:// endpoint (got: ${LISTEN})" ;;
esac

command -v "${CONFIG_BIN}" >/dev/null 2>&1 \
  || die "${CONFIG_BIN} not found; this add-on expects the valhalla-scripted image"

exec "${CONFIG_BIN}" \
  --logging-type std_out \
  --logging-color false \
  --mjolnir-tile-dir "" \
  --mjolnir-tile-extract "${TILES_TAR}" \
  --mjolnir-max-cache-size "${MAX_CACHE_BYTES}" \
  --mjolnir-global-synchronized-cache true \
  --mjolnir-concurrency "${SERVER_THREADS}" \
  --mjolnir-admin "" \
  --mjolnir-timezone "" \
  --mjolnir-landmarks "" \
  --mjolnir-transit-dir "" \
  --mjolnir-transit-feeds-dir "" \
  --mjolnir-traffic-extract "" \
  --additional-data-elevation "" \
  --loki-actions "trace_attributes,trace_route,locate,status" \
  --meili-default-search-radius 50 \
  --meili-default-breakage-distance 2000 \
  --meili-default-interpolation-distance 10 \
  --service-limits-trace-max-shape 16000 \
  --service-limits-trace-max-distance 500000 \
  --service-limits-status-allow-verbose true \
  --httpd-service-listen "${LISTEN}" \
  --httpd-service-timeout-seconds 120 \
  --httpd-service-drain-seconds 3 \
  --httpd-service-shutdown-seconds 1
