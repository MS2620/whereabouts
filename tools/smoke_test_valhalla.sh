#!/bin/sh
# Phase 0 smoke check for the valhalla_gb add-on.
#
# Sends the sample Scottish /trace_attributes request, validates the decoded
# Polyline6 geometry, road names and speed limits, measures warm latency and
# reports the container's physical memory.
#
# Two ways to run it:
#   * Home Assistant OS host (SSH add-on / local shell with docker): leave
#     --docker-exec unset. Requests use curl on the host; the add-on port 8002
#     is NOT published, so normally this means running it inside a shell that
#     shares the add-on network namespace (see --cpu-check below), OR use
#     --docker-exec.
#   * --docker-exec NAME: requests are run inside the container with
#     `docker exec NAME curl ...`. The request file and the validator are then
#     streamed over stdin, so no host path has to exist inside the container.
#
# If python3 is not available (the valhalla-scripted image has python3; the
# HAOS host shell may not), validation falls back to running the validator
# inside the container via --docker-exec, then to jq, then is skipped with a
# warning; percentile statistics fall back to awk.
#
# Exit codes: 0 pass, 1 invalid response/status, 2 budget exceeded in
# --strict mode, 3 usage/connectivity error.
set -eu

URL="http://127.0.0.1:8002"
CONTAINER=""
DOCKER_EXEC=""
REQUEST=""
SAMPLES=15
MAX_MS=150
MEMORY_LIMIT_MB=1200
STRICT=0
WARMUP=3
TIMEOUT=10
VALIDATOR=""

usage() {
  cat <<'USAGE'
Usage: smoke_test_valhalla.sh [options]

  --url URL             service base URL (default http://127.0.0.1:8002)
  --request FILE        trace_attributes request JSON (default: smoke/
                        trace_attributes_request.json next to this script)
  --container NAME      container name for docker stats (default: the
                        --docker-exec name when given)
  --docker-exec NAME    issue requests via `docker exec NAME curl ...`
  --samples N           latency samples after warm-up (default 15)
  --max-ms N            warm latency budget in ms (default 150)
  --memory-limit-mb N   RSS budget in MB (default 1200)
  --validator FILE      validate_trace_response.py path (default next to
                        this script)
  --strict              exit 2 when a budget is exceeded
  --timeout S           per-request curl timeout (default 10)
  -h, --help            this help
USAGE
}

die_usage() { echo "ERROR: $*" >&2; usage >&2; exit 3; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --url) [ "$#" -ge 2 ] || die_usage "--url needs a value"; URL="$2"; shift 2 ;;
    --request) [ "$#" -ge 2 ] || die_usage "--request needs a value"; REQUEST="$2"; shift 2 ;;
    --container) [ "$#" -ge 2 ] || die_usage "--container needs a value"; CONTAINER="$2"; shift 2 ;;
    --docker-exec) [ "$#" -ge 2 ] || die_usage "--docker-exec needs a value"; DOCKER_EXEC="$2"; shift 2 ;;
    --samples) [ "$#" -ge 2 ] || die_usage "--samples needs a value"; SAMPLES="$2"; shift 2 ;;
    --max-ms) [ "$#" -ge 2 ] || die_usage "--max-ms needs a value"; MAX_MS="$2"; shift 2 ;;
    --memory-limit-mb) [ "$#" -ge 2 ] || die_usage "--memory-limit-mb needs a value"; MEMORY_LIMIT_MB="$2"; shift 2 ;;
    --validator) [ "$#" -ge 2 ] || die_usage "--validator needs a value"; VALIDATOR="$2"; shift 2 ;;
    --timeout) [ "$#" -ge 2 ] || die_usage "--timeout needs a value"; TIMEOUT="$2"; shift 2 ;;
    --strict) STRICT=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown argument: $1" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
[ -n "$REQUEST" ] || REQUEST="$SCRIPT_DIR/smoke/trace_attributes_request.json"
[ -n "$VALIDATOR" ] || VALIDATOR="$SCRIPT_DIR/validate_trace_response.py"
[ -n "$CONTAINER" ] || CONTAINER="${DOCKER_EXEC:-addon_local_valhalla_gb}"
[ -r "$REQUEST" ] || die_usage "request file not readable: $REQUEST"

have() { command -v "$1" >/dev/null 2>&1; }
have_python() { have python3 && python3 -c 'import sys' >/dev/null 2>&1; }
have curl || die_usage "curl is required"
[ -z "$DOCKER_EXEC" ] || have docker || die_usage "docker is required for --docker-exec"

tmpdir="$(mktemp -d 2>/dev/null || mktemp -d -t whereabouts)"
trap 'rm -rf "$tmpdir"' EXIT INT TERM

http_get() {  # $1=path, body on stdout
  if [ -n "$DOCKER_EXEC" ]; then
    docker exec "$DOCKER_EXEC" curl -sS --max-time "$TIMEOUT" "$URL$1"
  else
    curl -sS --max-time "$TIMEOUT" "$URL$1"
  fi
}

http_status_verbose() {  # POST /status {"verbose":true}, body on stdout
  # Valhalla 3.9.x only reports has_tiles in the verbose status response,
  # which must be a POST with a JSON body; GET /status?verbose=true is ignored.
  if [ -n "$DOCKER_EXEC" ]; then
    printf '%s' '{"verbose":true}' | docker exec -i "$DOCKER_EXEC" curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary @- "$URL/status"
  else
    printf '%s' '{"verbose":true}' | curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary @- "$URL/status"
  fi
}

http_post_body() {  # POST request file, body on stdout
  if [ -n "$DOCKER_EXEC" ]; then
    docker exec -i "$DOCKER_EXEC" curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary @- "$URL/trace_attributes" < "$REQUEST"
  else
    curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary "@$REQUEST" "$URL/trace_attributes"
  fi
}

http_post_timed() {  # POST request file, prints seconds on stdout
  if [ -n "$DOCKER_EXEC" ]; then
    docker exec -i "$DOCKER_EXEC" curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary @- \
      -o /dev/null -w '%{time_total}' "$URL/trace_attributes" < "$REQUEST"
  else
    curl -sS --max-time "$TIMEOUT" \
      -X POST -H 'Content-Type: application/json' --data-binary "@$REQUEST" \
      -o /dev/null -w '%{time_total}' "$URL/trace_attributes"
  fi
}

echo "== Whereabouts phase 0 smoke check =="
if [ -n "$DOCKER_EXEC" ]; then
  echo "service : $URL (via docker exec $DOCKER_EXEC)"
else
  echo "service : $URL"
fi
echo "request : $REQUEST ($(wc -c < "$REQUEST" | tr -d ' ') bytes)"
echo

echo "-- status endpoint"
if ! http_get /status > "$tmpdir/status.json" 2>"$tmpdir/status.err"; then
  cat "$tmpdir/status.err" >&2
  echo "ERROR: GET /status failed; is the add-on running?" >&2
  exit 3
fi
if ! http_status_verbose > "$tmpdir/status-verbose.json" 2>"$tmpdir/status.err"; then
  cat "$tmpdir/status.err" >&2
  echo "ERROR: POST /status {\"verbose\":true} failed; is the add-on running?" >&2
  exit 3
fi
if have_python; then
  status_rc=0
  python3 - "$tmpdir/status.json" "$tmpdir/status-verbose.json" <<'PY' || status_rc=$?
import json, sys

def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception as exc:
        print(f"FAIL: {path} is not JSON: {exc}")
        raise SystemExit(1)

status = load(sys.argv[1])
verbose = load(sys.argv[2])
print("version:", verbose.get("version", status.get("version", "?")))
print("available_actions:", ", ".join(verbose.get("available_actions", [])))
print("has_tiles:", verbose.get("has_tiles"))
print("tileset_last_modified:", verbose.get("tileset_last_modified"))
for required in ("trace_attributes", "status"):
    if required not in verbose.get("available_actions", []):
        raise SystemExit(f"FAIL: /status does not list the {required} action")
if "has_tiles" not in verbose:
    # Only very old Valhalla builds omit it; fall back to a matcher query below.
    print("note: verbose /status has no has_tiles field; relying on the trace check")
elif not verbose.get("has_tiles"):
    raise SystemExit("FAIL: /status reports has_tiles=false; the tile extract did not load")
PY
elif have jq; then
  jq -r '"version: \(.version)\navailable_actions: \(.available_actions | join(", "))\nhas_tiles: \(.has_tiles)\ntileset_last_modified: \(.tileset_last_modified)"' "$tmpdir/status-verbose.json"
  status_rc=0
  jq -e '.available_actions | index("trace_attributes") != null and index("status") != null' "$tmpdir/status-verbose.json" >/dev/null \
    || { echo "FAIL: /status does not list trace_attributes and status" >&2; status_rc=1; }
  if jq -e 'has("has_tiles")' "$tmpdir/status-verbose.json" >/dev/null; then
    jq -e '.has_tiles == true' "$tmpdir/status-verbose.json" >/dev/null \
      || { echo "FAIL: /status reports has_tiles=false" >&2; status_rc=1; }
  else
    echo "note: verbose /status has no has_tiles field; relying on the trace check" >&2
  fi
else
  cat "$tmpdir/status-verbose.json"
  status_rc=0
fi
[ "$status_rc" -eq 0 ] || exit 1

echo
echo "-- warm-up ($WARMUP requests)"
warm=1
while [ "$warm" -le "$WARMUP" ]; do
  if ! http_post_timed > "$tmpdir/warm.time" 2>"$tmpdir/post.err"; then
    cat "$tmpdir/post.err" >&2
    echo "ERROR: POST /trace_attributes failed" >&2
    exit 3
  fi
  warm=$((warm + 1))
done

echo
echo "-- validating response"
response="$tmpdir/response.json"
if ! http_post_body > "$response" 2>"$tmpdir/post.err"; then
  cat "$tmpdir/post.err" >&2
  echo "ERROR: POST /trace_attributes returned no body" >&2
  exit 3
fi
[ -s "$response" ] || { echo "ERROR: empty trace_attributes response" >&2; exit 1; }

validation_rc=0
if [ -r "$VALIDATOR" ] && have_python; then
  python3 "$VALIDATOR" "$response" || validation_rc=1
elif [ -r "$VALIDATOR" ] && [ -n "$DOCKER_EXEC" ] && have docker; then
  # The HAOS host may have no python3, but the valhalla-scripted image does.
  # Copy the validator into the container's /tmp and run it there.
  if docker exec -i "$DOCKER_EXEC" sh -c 'cat > /tmp/validate_trace_response.py' < "$VALIDATOR" 2>/dev/null; then
    docker exec -i "$DOCKER_EXEC" python3 /tmp/validate_trace_response.py < "$response" || validation_rc=1
    docker exec "$DOCKER_EXEC" rm -f /tmp/validate_trace_response.py >/dev/null 2>&1 || true
  else
    echo "WARNING: could not copy validator into $DOCKER_EXEC; skipping deep validation" >&2
  fi
elif have jq; then
  echo "(python3/validator unavailable; jq fallback checks)"
  jq -e '(.shape | length) > 10' "$response" >/dev/null || { echo "FAIL: missing shape"; validation_rc=1; }
  jq -e '(.edges | length) > 0' "$response" >/dev/null || { echo "FAIL: missing edges"; validation_rc=1; }
  jq -e '[.edges[] | select(.speed_limit != null)] | length > 0' "$response" >/dev/null || { echo "FAIL: no edge speed_limit"; validation_rc=1; }
  jq -e '(.matched_points | length) > 0' "$response" >/dev/null || { echo "FAIL: missing matched_points"; validation_rc=1; }
  jq -r '"edges: \(.edges | length), matched_points: \(.matched_points | length), confidence: \(.confidence_score)"' "$response"
else
  echo "WARNING: no python3 with validator and no jq; skipping response validation" >&2
fi
[ "$validation_rc" -eq 0 ] || exit 1

echo
echo "-- latency ($SAMPLES samples, warm cache)"
: > "$tmpdir/times.txt"
i=1
while [ "$i" -le "$SAMPLES" ]; do
  if ! http_post_timed > "$tmpdir/sample.time" 2>"$tmpdir/post.err"; then
    cat "$tmpdir/post.err" >&2
    echo "ERROR: request $i failed" >&2
    exit 3
  fi
  tr -d '\r\n' < "$tmpdir/sample.time" >> "$tmpdir/times.txt"
  printf '\n' >> "$tmpdir/times.txt"
  i=$((i + 1))
done

summary_rc=0
if have_python; then
  python3 - "$tmpdir/times.txt" "$MAX_MS" <<'PY' || summary_rc=$?
import statistics, sys
values = sorted(float(line) * 1000.0 for line in open(sys.argv[1]) if line.strip())
budget = float(sys.argv[2])
if not values:
    raise SystemExit("no timing samples")
median = statistics.median(values)
p95 = values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]
print(f"min={values[0]:.1f} ms  median={median:.1f} ms  p95={p95:.1f} ms  max={values[-1]:.1f} ms")
print(f"budget={budget:.0f} ms  median={'OK' if median <= budget else 'OVER'}  p95={'OK' if p95 <= budget else 'OVER'}")
raise SystemExit(0 if median <= budget else 2)
PY
elif have awk; then
  awk -v budget="$MAX_MS" '
    { v = $1 * 1000.0; n++; sum += v; if (n == 1 || v < min) min = v; if (n == 1 || v > max) max = v; a[n] = v }
    END {
      if (!n) exit 3;
      for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (a[j] < a[i]) { t = a[i]; a[i] = a[j]; a[j] = t }
      median = (n % 2) ? a[(n + 1) / 2] : (a[n / 2] + a[n / 2 + 1]) / 2;
      printf "min=%.1f ms  median=%.1f ms  max=%.1f ms\n", min, median, max;
      printf "budget=%.0f ms  median=%s\n", budget, (median <= budget ? "OK" : "OVER");
      exit (median <= budget ? 0 : 2);
    }' "$tmpdir/times.txt" || summary_rc=$?
else
  echo "raw samples (s):"; cat "$tmpdir/times.txt"
fi

echo
echo "-- memory"
memory_rc=0
if have docker; then
  stats="$(docker stats --no-stream --format '{{.MemUsage}}' "$CONTAINER" 2>/dev/null || true)"
  if [ -n "$stats" ]; then
    usage="${stats%%/*}"
    echo "docker stats $CONTAINER: $stats"
    rss_mb="$(printf '%s' "$usage" | tr -d ' ' | awk '
      /KiB$/{sub(/KiB$/,""); v=$1/1024}
      /MiB$/{sub(/MiB$/,""); v=$1}
      /GiB$/{sub(/GiB$/,""); v=$1*1024}
      /kB$/{sub(/kB$/,""); v=$1/1024}
      /MB$/{sub(/MB$/,""); v=$1}
      /GB$/{sub(/GB$/,""); v=$1*1024}
      END{if (v != "") printf "%.0f", v}')"
    if [ -n "$rss_mb" ]; then
      if [ "$rss_mb" -ge "$MEMORY_LIMIT_MB" ]; then
        echo "WARNING: RSS ${rss_mb} MB is at or above the ${MEMORY_LIMIT_MB} MB phase 0 budget" >&2
        memory_rc=2
      else
        echo "RSS ${rss_mb} MB is within the ${MEMORY_LIMIT_MB} MB budget"
      fi
    else
      echo "WARNING: could not parse memory usage '$stats'" >&2
    fi
  else
    echo "WARNING: container $CONTAINER not found; skipping docker stats" >&2
  fi
else
  echo "WARNING: docker not available; skipping memory check" >&2
fi

echo
if [ "$summary_rc" -eq 0 ] && [ "$memory_rc" -eq 0 ]; then
  echo "RESULT: pass"
  exit 0
fi
if [ "$STRICT" -eq 1 ]; then
  echo "RESULT: fail (budget exceeded, --strict)" >&2
  exit 2
fi
echo "RESULT: pass with warnings (budget exceeded; not a failure without --strict)"
echo "Note: 150 ms and 1.2 GB are HAOS-host targets; Docker Desktop timings are not comparable."
exit 0
