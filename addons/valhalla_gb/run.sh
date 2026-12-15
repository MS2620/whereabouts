#!/usr/bin/env bash
# valhalla_gb add-on entrypoint.
#
# Validates the pre-built Great Britain tile extract, generates a lean runtime
# configuration and starts valhalla_service in the foreground.
#
# Hard rules enforced here:
#   * the /share mount is read-only; nothing is written outside /data
#   * no tile building happens on Home Assistant OS (no valhalla_build_tiles,
#     no PBF download, no admin/timezone build)
#   * Valhalla listens on the Supervisor-internal network only
set -euo pipefail

DATA_DIR="${DATA_DIR:-/data}"
OPTIONS_FILE="${OPTIONS_FILE:-${DATA_DIR}/options.json}"
CONFIG_FILE="${DATA_DIR}/valhalla.json"
DEFAULT_TILES_TAR="/share/valhalla/valhalla_tiles.tar"
MIN_TILES_BYTES=1048576
EXPECTED_TILES_BYTES=2147483648
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log()  { printf '[valhalla_gb] %s\n' "$*"; }
warn() { printf '[valhalla_gb] WARNING: %s\n' "$*" >&2; }
die()  { printf '[valhalla_gb] ERROR: %s\n' "$*" >&2; exit 1; }

# Read one add-on option from /data/options.json.  jq is present in the
# valhalla-scripted image; python3 is the fallback so the logic can also be
# exercised offline (see tools/validate_phase0.py).
OPTIONS_PARSER=""
if [ -r "${OPTIONS_FILE}" ]; then
  if command -v jq >/dev/null 2>&1; then
    OPTIONS_PARSER="jq"
  elif command -v python3 >/dev/null 2>&1; then
    OPTIONS_PARSER="python3"
  else
    die "${OPTIONS_FILE} exists but neither jq nor python3 is available to read it; refusing to silently ignore the add-on options"
  fi
fi

# Python helper: prints one option or nothing.  A malformed options file is a
# fatal error rather than a silent fallback, because the Supervisor would
# otherwise start the service with the wrong tile path or budget.
run_python() {
  PYTHONIOENCODING=utf-8 python3 -c '
import json, sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        data = json.load(handle)
except FileNotFoundError:
    raise SystemExit(4)
except Exception as exc:
    print(f"cannot parse {sys.argv[1]}: {exc}", file=sys.stderr)
    raise SystemExit(5)

value = data.get(sys.argv[2])
if value is None:
    raise SystemExit(0)
if isinstance(value, bool):
    print("true" if value else "false")
elif isinstance(value, float) and value.is_integer():
    print(int(value))
else:
    print(value)
' "${OPTIONS_FILE}" "$1"
}

read_option() {
  local key="$1" fallback="${2-}" value="" rc=0
  if [ -n "${OPTIONS_PARSER}" ]; then
    if [ "${OPTIONS_PARSER}" = "jq" ]; then
      value="$(jq -r --arg k "${key}" \
        'if has($k) then (.[$k] | tostring) else empty end' \
        "${OPTIONS_FILE}" 2>/dev/null)" || {
          die "cannot parse ${OPTIONS_FILE}; fix the add-on configuration"
        }
    else
      value="$(run_python "${key}")" || rc=$?
      if [ "${rc}" -eq 5 ]; then
        die "cannot parse ${OPTIONS_FILE}; fix the add-on configuration"
      elif [ "${rc}" -ne 0 ] && [ "${rc}" -ne 4 ]; then
        die "could not read ${OPTIONS_FILE} (exit ${rc})"
      fi
    fi
  fi
  if [ -n "${value}" ]; then printf '%s' "${value}"; else printf '%s' "${fallback}"; fi
}

TILES_TAR="$(read_option tiles_tar "${DEFAULT_TILES_TAR}")"
SERVER_THREADS="$(read_option server_threads 2)"
MAX_CACHE_MB="$(read_option max_cache_size_mb 512)"

case "${TILES_TAR}" in
  /*) ;;
  *) die "tiles_tar must be an absolute container path (got: ${TILES_TAR})" ;;
esac
[ -f "${TILES_TAR}" ] || die "tiles_tar not found: ${TILES_TAR}. Copy valhalla_tiles.tar from the build PC into /share/valhalla/ first."
[ -r "${TILES_TAR}" ] || die "tiles_tar is not readable: ${TILES_TAR}"

case "${SERVER_THREADS}" in
  ''|*[!0-9]*) die "server_threads must be an integer (got: ${SERVER_THREADS})" ;;
esac
{ [ "${SERVER_THREADS}" -ge 1 ] && [ "${SERVER_THREADS}" -le 4 ]; } \
  || die "server_threads must be between 1 and 4 (got: ${SERVER_THREADS})"

case "${MAX_CACHE_MB}" in
  ''|*[!0-9]*) die "max_cache_size_mb must be an integer (got: ${MAX_CACHE_MB})" ;;
esac
{ [ "${MAX_CACHE_MB}" -ge 256 ] && [ "${MAX_CACHE_MB}" -le 2048 ]; } \
  || die "max_cache_size_mb must be between 256 and 2048 (got: ${MAX_CACHE_MB})"
MAX_CACHE_BYTES=$((MAX_CACHE_MB * 1024 * 1024))

TILES_BYTES="$(stat -c %s "${TILES_TAR}" 2>/dev/null || echo 0)"
[ "${TILES_BYTES}" -gt 0 ] || die "could not determine the size of ${TILES_TAR}"
[ "${TILES_BYTES}" -ge "${MIN_TILES_BYTES}" ] \
  || die "tiles_tar is only ${TILES_BYTES} bytes; this looks like a truncated or wrong file"
if [ "${TILES_BYTES}" -lt "${EXPECTED_TILES_BYTES}" ]; then
  warn "tiles_tar is $((TILES_BYTES / 1048576)) MiB; a full Great Britain extract is usually 5-7 GiB."
fi

# valhalla_build_extract writes an index.bin entry first; Valhalla can fall
# back to scanning tile file names, but a missing index makes startup slower.
first_entry="$(head -c 100 "${TILES_TAR}" | tr -d '\000')"
if [ "${first_entry}" = "index.bin" ]; then
  log "tile extract index found (index.bin)"
else
  warn "first tar entry is '${first_entry:-<empty>}' (expected index.bin). Startup will still work but may be slower; rebuild the extract with tools/build_gb_tiles.ps1."
fi

# The add-on declares the share mount read_only: true.  Verify it instead of
# trusting it, and refuse to stay silent if someone changed config.yaml.
if ( exec 9>>"${TILES_TAR}" ) 2>/dev/null; then
  warn "tiles_tar is writable from inside the container; config.yaml should declare 'map: share read_only: true'. Continuing, but no writes will be performed."
else
  log "tiles_tar mount is read-only"
fi

mkdir -p "${DATA_DIR}"
log "generating runtime config (threads=${SERVER_THREADS}, cache=${MAX_CACHE_MB} MiB, tiles=${TILES_TAR})"
TILES_TAR="${TILES_TAR}" \
SERVER_THREADS="${SERVER_THREADS}" \
MAX_CACHE_BYTES="${MAX_CACHE_BYTES}" \
LISTEN="tcp://0.0.0.0:8002" \
  "${SELF_DIR}/make_valhalla_config.sh" > "${CONFIG_FILE}.tmp"
mv -f "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
chmod 0644 "${CONFIG_FILE}"

if command -v python3 >/dev/null 2>&1; then
  python3 - "${CONFIG_FILE}" "${TILES_TAR}" "${MAX_CACHE_BYTES}" "${SERVER_THREADS}" <<'PY' \
    || die "generated valhalla.json failed validation"
import json
import sys

path, tiles_tar, max_cache_bytes, threads = sys.argv[1:5]
with open(path, encoding="utf-8") as handle:
    config = json.load(handle)
mjolnir = config["mjolnir"]
assert mjolnir["tile_extract"] == tiles_tar, mjolnir["tile_extract"]
assert mjolnir["tile_dir"] == "", mjolnir["tile_dir"]
assert int(mjolnir["max_cache_size"]) == int(max_cache_bytes)
assert mjolnir["global_synchronized_cache"] is True
assert int(mjolnir["concurrency"]) == int(threads)
assert config["httpd"]["service"]["listen"].startswith("tcp://")
assert int(config["service_limits"]["trace"]["max_shape"]) == 16000
assert float(config["service_limits"]["trace"]["max_distance"]) == 500000.0
print("[valhalla_gb] runtime config validated")
PY
else
  warn "python3 not available; skipping generated config validation"
fi

command -v valhalla_service >/dev/null 2>&1 \
  || die "valhalla_service not found in PATH (unexpected base image)"
version="$(valhalla_service --version 2>/dev/null | tr -d '\r\n' || true)"
log "starting valhalla_service${version:+ (${version})} on tcp://0.0.0.0:8002 (Supervisor-internal network only)"
log "no tile building is performed on this host"

exec valhalla_service "${CONFIG_FILE}" "${SERVER_THREADS}"
