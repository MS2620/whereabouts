#!/usr/bin/env python3
"""Offline (no Docker, no network) validation of the Whereabouts phase 0 artefacts.

Checks:
  * the app store offers Whereabouts only, not the retired valhalla_gb app
  * addons/valhalla_gb/legacy-config.yaml structure and safety properties
  * addons/valhalla_gb/Dockerfile image pinning and absence of build steps
  * run.sh / make_valhalla_config.sh syntax and build/tile guards
  * smoke fixtures decode as Polyline6 and match the sample A96 trace
  * the PowerShell tools parse and always reach Docker through DockerHost.ps1
    (so a WSL-only Docker setup works and paths are translated)
  * optionally, the exact config flags in make_valhalla_config.sh are run
    through a real (or faithful copy of) valhalla_build_config

Exit code 0 = all checks passed, 1 = at least one failure.  Skipped checks are
reported and do not fail the run.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ADDON = REPO / "addons" / "valhalla_gb"
TOOLS = REPO / "tools"

FAILURES: list[str] = []
SKIPS: list[str] = []


def ok(message: str) -> None:
    print(f"  ok    {message}")


def fail(message: str) -> None:
    FAILURES.append(message)
    print(f"  FAIL  {message}")


def skip(message: str) -> None:
    SKIPS.append(message)
    print(f"  skip  {message}")


def check(condition: bool, message: str) -> bool:
    if condition:
        ok(message)
        return True
    fail(message)
    return False


# --- minimal YAML subset -----------------------------------------------------
def _strip_comment(line: str) -> str:
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index]
    return line


def _split_key_value(text: str):
    quote = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == ":":
            return text[:index].strip(), text[index + 1:].strip()
    return None


def parse_yaml_subset(text: str):
    """Parses the block-style YAML used by config.yaml.

    Supports top-level scalars, top-level lists of scalars, top-level lists of
    mappings (one level of keys), and top-level mappings of scalars.  Anything
    else raises so an unexpected edit is noticed rather than silently mis-read.
    """
    rows = []
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        rows.append((indent, line.strip()))

    root: dict = {}
    index = 0
    count = len(rows)
    while index < count:
        indent, body = rows[index]
        if indent != 0:
            raise ValueError(f"unexpected indentation: {body!r}")
        pair = _split_key_value(body)
        if pair is None:
            raise ValueError(f"not a mapping entry: {body!r}")
        key, value = pair
        if value:
            root[key] = _scalar(value)
            index += 1
            continue
        # container: decide list vs mapping from the next line
        index += 1
        if index >= count or rows[index][0] == 0:
            root[key] = None
            continue
        child_indent = rows[index][0]
        if rows[index][1].startswith("- ") or rows[index][1] == "-":
            items = []
            current_item = None
            while index < count and rows[index][0] == child_indent:
                item = rows[index][1]
                if not item.startswith("- "):
                    raise ValueError(f"mixed list/mapping under {key!r}: {item!r}")
                rest = item[2:].strip()
                pair = _split_key_value(rest)
                if pair is None:
                    current_item = None
                    items.append(_scalar(rest))
                else:
                    item_key, item_value = pair
                    current_item = {item_key: _scalar(item_value) if item_value else None}
                    items.append(current_item)
                index += 1
                # optional deeper keys for this mapping item
                while (index < count and current_item is not None
                       and rows[index][0] > child_indent):
                    deeper = rows[index][1]
                    pair = _split_key_value(deeper)
                    if pair is None:
                        raise ValueError(f"unsupported line under list item: {deeper!r}")
                    deeper_key, deeper_value = pair
                    current_item[deeper_key] = _scalar(deeper_value) if deeper_value else None
                    index += 1
            root[key] = items
        else:
            mapping = {}
            while index < count and rows[index][0] == child_indent:
                pair = _split_key_value(rows[index][1])
                if pair is None:
                    raise ValueError(f"unsupported mapping line under {key!r}: {rows[index][1]!r}")
                child_key, child_value = pair
                if not child_value:
                    raise ValueError(f"nested mappings deeper than 2 levels are unsupported: {child_key!r}")
                mapping[child_key] = _scalar(child_value)
                index += 1
            root[key] = mapping
    return root


def _scalar(value: str):
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        return value[1:-1]
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1]
    if value in ("true", "false"):
        return value == "true"
    if value in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def load_yaml(path: Path):
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
    except Exception:
        return parse_yaml_subset(text), "built-in subset parser"
    return yaml.safe_load(text), "PyYAML"



def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None

# --- app store ---------------------------------------------------------------
def check_store():
    """Home Assistant offers every folder that has a config.yaml, config.yml or config.json."""
    print("app store")
    offered = sorted(path.parent.name for path in (REPO / "addons").glob("*/config.*"))
    check(offered == ["whereabouts"], f"only whereabouts is offered (found {offered})")


# --- legacy-config.yaml ------------------------------------------------------
def check_config():
    print("legacy-config.yaml")
    path = ADDON / "legacy-config.yaml"
    if not check(path.is_file(), "legacy-config.yaml exists"):
        return
    config, parser_name = load_yaml(path)
    ok(f"parsed with {parser_name}")
    expected_keys = {
        "name", "version", "slug", "description", "arch", "startup", "boot",
        "init", "timeout", "watchdog", "map", "options", "schema",
    }
    check(set(config) == expected_keys, f"top-level keys are exactly {sorted(expected_keys)}")
    check(config.get("slug") == "valhalla_gb", "slug is valhalla_gb")
    check(config.get("version") == "1.0.1", "version is 1.0.1")
    check(config.get("arch") == ["amd64"], "arch is amd64 only")
    check(config.get("init") is False, "init: false (no s6 in the image)")
    check(config.get("startup") == "services", "startup: services")
    check("ports" not in config, "no ports: block (service stays on the Supervisor network)")
    maps = config.get("map") or []
    check(len(maps) == 1 and maps[0].get("type") == "share", "single map entry is share")
    check(maps and maps[0].get("read_only") is True, "share mount is read_only: true")
    watchdog = str(config.get("watchdog", ""))
    check("/status" in watchdog and "PORT:8002" in watchdog,
          "watchdog polls the /status endpoint on container port 8002")

    options = config.get("options") or {}
    schema = config.get("schema") or {}
    check(set(options) == set(schema), "options and schema declare the same keys")
    check(set(options) == {"tiles_tar", "server_threads", "max_cache_size_mb"},
          "options are exactly tiles_tar, server_threads, max_cache_size_mb")
    check(options.get("tiles_tar") == "/share/valhalla/valhalla_tiles.tar",
          "default tiles_tar is /share/valhalla/valhalla_tiles.tar")
    check(schema.get("tiles_tar") == "str", "tiles_tar schema is str")
    for key, pattern in (("server_threads", r"^int\((\d+),(\d+)\)$"),
                         ("max_cache_size_mb", r"^int\((\d+),(\d+)\)$")):
        match = re.fullmatch(pattern, str(schema.get(key, "")))
        if not match:
            fail(f"schema {key} is not int(min,max): {schema.get(key)!r}")
            continue
        low, high = int(match.group(1)), int(match.group(2))
        default = to_int(options.get(key))
        check(default is not None and low <= default <= high,
              f"{key} default {default} is within schema range {low}-{high}")
    check(schema.get("server_threads") == "int(1,4)", "server_threads range is 1-4")
    check(schema.get("max_cache_size_mb") == "int(256,2048)", "max_cache_size_mb range is 256-2048")


# --- Dockerfile --------------------------------------------------------------
def check_dockerfile():
    print("Dockerfile")
    path = ADDON / "Dockerfile"
    if not check(path.is_file(), "Dockerfile exists"):
        return
    text = path.read_text(encoding="utf-8")
    check(":latest" not in text, "base image is tag-pinned (no :latest)")
    match = re.search(r"ARG VALHALLA_IMAGE=(\S+)", text)
    check(bool(match) and re.search(r":\d+\.\d+\.\d+$", match.group(1)) if match else False,
          "VALHALLA_IMAGE is pinned to an x.y.z tag")
    check("valhalla_build_tiles" not in text, "Dockerfile never calls valhalla_build_tiles")
    check("tile_urls" not in text and "download.geofabrik" not in text,
          "Dockerfile does not download OSM data")
    check("COPY run.sh" in text and "COPY make_valhalla_config.sh" in text,
          "both scripts are copied into the image")
    check("EXPOSE 8002" in text, "EXPOSE 8002 is container-internal only")
    check("HEALTHCHECK" in text and "/status" in text, "HEALTHCHECK probes /status")
    check(re.search(r"ENTRYPOINT \[\"[^\"]*run\.sh\"\]", text) is not None,
          "ENTRYPOINT is run.sh")


# --- shell scripts -----------------------------------------------------------
def run_bash_syntax(path: Path) -> bool:
    bash = shutil.which("bash")
    if not bash:
        skip(f"bash not found; cannot syntax-check {path.name}")
        return True
    result = subprocess.run([bash, "-n", str(path)], capture_output=True, text=True)
    if result.returncode == 0:
        ok(f"bash -n {path.name}")
        return True
    fail(f"bash -n {path.name}: {result.stderr.strip()}")
    return False


def check_scripts():
    print("add-on scripts")
    run_path = ADDON / "run.sh"
    cfg_path = ADDON / "make_valhalla_config.sh"
    for path in (run_path, cfg_path):
        if not check(path.is_file(), f"{path.name} exists"):
            continue
        if not run_bash_syntax(path):
            continue
        text = path.read_text(encoding="utf-8")
        # Comments may explain what is deliberately not done; only executable
        # lines matter for these guards.
        code = "\n".join(
            line for line in text.splitlines()
            if not line.lstrip().startswith("#")
        )
        check("set -euo pipefail" in text, f"{path.name} uses set -euo pipefail")
        check("${SELF_DIR}/make_valhalla_config.sh" in text if path.name == "run.sh" else True,
              "run.sh locates make_valhalla_config.sh next to itself")
        check('DATA_DIR="${DATA_DIR:-/data}"' in text if path.name == "run.sh" else True,
              "run.sh defaults its data dir to /data")
        check("valhalla_build_tiles" not in code, f"{path.name} does not build tiles")
        check("tile_urls" not in code and "download.geofabrik" not in code,
              f"{path.name} does not download PBF data")
        check("apt-get" not in code and "wget " not in code,
              f"{path.name} does not install or fetch packages at runtime")
        writes_share = re.search(r"(?:>>?|\btee\b)\s*[^\n]*?/share/", code)
        check(writes_share is None,
              f"{path.name} never writes into /share"
              + (f" (found: {writes_share.group(0).strip()!r})" if writes_share else ""))

    if run_path.is_file():
        text = run_path.read_text(encoding="utf-8")
        check("exec valhalla_service" in text, "run.sh execs valhalla_service (foreground)")
        check('TILES_TAR="$(read_option tiles_tar' in text,
              "run.sh reads tiles_tar from /data/options.json")
        check("stat -c %s" in text, "run.sh checks the tar size")
        check("read-only" in text, "run.sh mentions the read-only mount expectation")
        check("tcp://0.0.0.0:8002" in text, "run.sh listens on the Supervisor-internal network")

    if cfg_path.is_file():
        text = cfg_path.read_text(encoding="utf-8")
        for flag, value in (
            ("--mjolnir-tile-extract", '"${TILES_TAR}"'),
            ("--mjolnir-tile-dir", '""'),
            ("--mjolnir-max-cache-size", '"${MAX_CACHE_BYTES}"'),
            ("--mjolnir-global-synchronized-cache", "true"),
            ("--mjolnir-concurrency", '"${SERVER_THREADS}"'),
            ("--mjolnir-admin", '""'),
            ("--mjolnir-timezone", '""'),
            ("--mjolnir-traffic-extract", '""'),
            ("--additional-data-elevation", '""'),
            ("--loki-actions", '"trace_attributes,trace_route,locate,status"'),
            ("--service-limits-trace-max-shape", "16000"),
            ("--service-limits-trace-max-distance", "500000"),
            ("--meili-default-search-radius", "50"),
            ("--meili-default-breakage-distance", "2000"),
        ):
            check(f"{flag} {value}" in text, f"make_valhalla_config.sh sets {flag} {value}")


# --- smoke fixtures ----------------------------------------------------------
def decode_polyline(encoded: str, precision: int = 6):
    factor = 10 ** precision
    points = []
    index = 0
    lat = lon = 0
    while index < len(encoded):
        values = []
        for _ in range(2):
            shift = 0
            result = 0
            while True:
                if index >= len(encoded):
                    raise ValueError("truncated polyline")
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else (result >> 1))
        lat += values[0]
        lon += values[1]
        points.append((lat / factor, lon / factor))
    return points


EXPECTED_NODES = [
    (57.6502147, -3.3147866),
    (57.6502524, -3.3142562),
    (57.6502643, -3.3140460),
    (57.6502778, -3.3137536),
    (57.6502824, -3.3133234),
    (57.6502882, -3.3131721),
    (57.6502933, -3.3129606),
    (57.6502846, -3.3125754),
    (57.6502677, -3.3123102),
    (57.6502528, -3.3121297),
    (57.6502436, -3.3120591),
    (57.6502104, -3.3118604),
    (57.6501886, -3.3117295),
    (57.6501434, -3.3115176),
    (57.6501018, -3.3113569),
    (57.6500224, -3.3110553),
    (57.6499840, -3.3109377),
    (57.6499489, -3.3108300),
    (57.6497120, -3.3101243),
]

REQUEST_ATTRIBUTES = {
    "edge.names", "edge.length", "edge.speed_limit", "edge.speed",
    "edge.road_class", "edge.way_id", "edge.begin_shape_index",
    "edge.end_shape_index", "matched.point", "matched.edge_index",
    "matched.distance_along_edge", "matched.type", "shape",
    # Without this, Valhalla 3.9.x omits confidence_score even though the
    # validator requires it (verified against a real 3.9.3 container).
    "confidence_score",
}


def check_fixtures():
    print("smoke fixtures")
    request_path = TOOLS / "smoke" / "trace_attributes_request.json"
    sample_path = TOOLS / "smoke" / "trace_attributes_sample.json"
    for path in (request_path, sample_path):
        check(path.is_file(), f"{path.relative_to(REPO)} exists")

    if request_path.is_file():
        request = json.loads(request_path.read_text(encoding="utf-8"))
        check(request.get("costing") == "auto", "request costing is auto")
        check(request.get("shape_match") == "map_snap", "request shape_match is map_snap")
        check(request.get("use_timestamps") is True, "request use_timestamps is true")
        check(request.get("units") == "kilometers", "request units are kilometers")
        options = request.get("trace_options") or {}
        check(options.get("gps_accuracy") == 10.0, "trace_options.gps_accuracy is 10.0")
        check(options.get("search_radius") == 45.0, "trace_options.search_radius is 45.0")
        check(options.get("breakage_distance") == 2000.0, "trace_options.breakage_distance is 2000.0")
        check(options.get("interpolation_distance") == 10.0, "trace_options.interpolation_distance is 10.0")
        check(options.get("turn_penalty_factor") == 200, "trace_options.turn_penalty_factor is 200")
        filters = request.get("filters") or {}
        check(filters.get("action") == "include", "filters.action is include")
        check(set(filters.get("attributes") or []) == REQUEST_ATTRIBUTES,
              "filter attributes match the plan list")
        shape = request.get("shape") or []
        check(len(shape) >= 10, "request shape has at least 10 points")
        times = [point.get("time") for point in shape]
        check(all(isinstance(t, int) for t in times), "every shape point has an integer time")
        check(times == sorted(times), "shape times are non-decreasing")
        coords = [(round(point["lat"], 7), round(point["lon"], 7)) for point in shape]
        expected = [(round(lat, 7), round(lon, 7)) for lat, lon in EXPECTED_NODES]
        check(coords == expected, "request shape follows the sampled A96 nodes")
        gaps = [abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(coords, expected)]
        check(all(gap < 1e-7 for gap in gaps), "request node coordinates match at 1e-7")

    if sample_path.is_file():
        sample = json.loads(sample_path.read_text(encoding="utf-8"))
        shape = sample.get("shape")
        try:
            points = decode_polyline(shape, precision=6)
            ok(f"sample shape decodes as Polyline6 ({len(points)} points)")
        except Exception as exc:
            fail(f"sample shape is not Polyline6: {exc}")
            points = []
        if points:
            first, last = points[0], points[-1]
            check(abs(first[0] - EXPECTED_NODES[0][0]) < 1e-6 and abs(first[1] - EXPECTED_NODES[0][1]) < 1e-6,
                  "decoded first point is the A96 start node")
            check(abs(last[0] - EXPECTED_NODES[-1][0]) < 1e-6 and abs(last[1] - EXPECTED_NODES[-1][1]) < 1e-6,
                  "decoded last point is the A96 end node")
            try:
                decoded_at_5 = decode_polyline(shape, precision=5)
                wrong = abs(decoded_at_5[0][0] - EXPECTED_NODES[0][0]) > 1e-3
                check(wrong, "decoding at precision 5 is detectably wrong (guards against 1e5)")
            except Exception:
                ok("decoding at precision 5 fails (guards against 1e5)")
        edges = sample.get("edges") or []
        names = {name for edge in edges for name in (edge.get("names") or [])}
        check({"A96", "Alexandra Road"} <= names, "sample edges name A96 and Alexandra Road")
        check(all(edge.get("speed_limit") for edge in edges), "sample edges carry speed_limit")
        check(all(isinstance(edge.get("way_id"), int) for edge in edges), "sample edges carry way_id")
        matched = sample.get("matched_points") or []
        check(len(matched) == len(EXPECTED_NODES), "sample matched_points line up with shape points")
        check(all(point.get("type") in ("matched", "interpolated", "unmatched") for point in matched),
              "sample matched_points types are valid")
        confidence = sample.get("confidence_score")
        check(isinstance(confidence, (int, float)) and 0.0 <= confidence <= 1.0,
              "sample confidence_score is a fraction")


# --- PowerShell tooling ------------------------------------------------------
PS_TOOLS = [
    "DockerHost.ps1",
    "build_gb_tiles.ps1",
    "extract_gb_pmtiles.ps1",
    "smoke_test_valhalla.ps1",
    "test_container.ps1",
]


def check_powershell():
    print("PowerShell tools")
    missing = [name for name in PS_TOOLS if not (TOOLS / name).is_file()]
    if not check(not missing, f"all PowerShell tools exist ({', '.join(PS_TOOLS)})"):
        fail(f"missing PowerShell tools: {', '.join(missing)}")
        return

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        skip("pwsh not found; cannot parse-check the PowerShell tools")
    else:
        # `-Command` does not populate $args reliably; embed the (quoted)
        # paths instead and keep the check itself in one line-comment-free blob.
        quoted = ",".join("'" + str(TOOLS / name).replace("'", "''") + "'" for name in PS_TOOLS)
        script = (
            f"@({quoted}) | ForEach-Object {{"
            "  $t=$null; $e=$null;"
            "  [void][System.Management.Automation.Language.Parser]::ParseFile($_,[ref]$t,[ref]$e);"
            "  if ($e -and $e.Count) {"
            "    foreach ($x in $e) { Write-Output (\"PARSE $_ $($x.Extent.StartLineNumber): $($x.Message)\") }"
            "  } else { Write-Output \"OK $_\" }"
            "}"
        )
        result = subprocess.run(
            [pwsh, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True,
        )
        parsed = 0
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("OK "):
                parsed += 1
            elif line.startswith("PARSE "):
                fail(line[len("PARSE "):])
        if result.returncode != 0 and not result.stdout.strip():
            fail(f"pwsh parse check failed to run: {result.stderr.strip()}")
        else:
            check(parsed == len(PS_TOOLS), f"pwsh parses all {len(PS_TOOLS)} tool scripts")

    dockerhost = (TOOLS / "DockerHost.ps1").read_text(encoding="utf-8")
    for needle, message in (
        ("wsl.exe -d", "DockerHost.ps1 can run docker through WSL"),
        ("wslpath", "DockerHost.ps1 translates Windows paths with wslpath"),
        ("-e docker", "DockerHost.ps1 uses `wsl.exe -e docker` (argv preserved)"),
        ("PositionalBinding", "Invoke-WhereaboutsDocker disables positional binding"),
    ):
        check(needle in dockerhost, message)
    # `wsl.exe -- cmd` re-splits argv; the working invocations use `-e`.
    check(not re.search(r"& wsl\.exe[^\r\n]*\s--\s", dockerhost),
          "DockerHost.ps1 never invokes `wsl.exe --` (it re-splits arguments)")

    for name in ("build_gb_tiles.ps1", "smoke_test_valhalla.ps1", "test_container.ps1"):
        text = (TOOLS / name).read_text(encoding="utf-8")
        check("DockerHost.ps1" in text, f"{name} uses the shared Docker helper")
        # A bare `docker ...` invocation only works where docker.exe exists;
        # every call must go through the helper's argv-preserving wrapper.
        # Only command lines count, not prose in comments or help text.
        bare = [
            line.strip() for line in text.splitlines()
            if re.match(r"^\s*(?:&\s*)?docker\s+(run|exec|ps|stats|build|pull|image|inspect|logs|rm)\b", line)
            or re.search(r"\|\s*&\s*docker\b", line)
        ]
        check(not bare, f"{name} has no direct docker CLI calls"
              + (f" (found: {bare[0]!r})" if bare else ""))

    build = (TOOLS / "build_gb_tiles.ps1").read_text(encoding="utf-8")
    check("ConvertTo-WhereaboutsWslPath" in build,
          "build_gb_tiles.ps1 translates the -v mount source for WSL docker")
    smoke = (TOOLS / "smoke_test_valhalla.ps1").read_text(encoding="utf-8")
    check('{"verbose":true}' in smoke,
          "smoke_test_valhalla.ps1 asks for the verbose /status (has_tiles)")

    # The shell smoke check must use verbose status too, or has_tiles is absent.
    shell = (TOOLS / "smoke_test_valhalla.sh").read_text(encoding="utf-8")
    check("http_status_verbose" in shell and '"verbose":true' in shell,
          "smoke_test_valhalla.sh asks for the verbose /status (has_tiles)")
    check("docker exec" in shell, "smoke_test_valhalla.sh supports --docker-exec")


# --- optional: real valhalla_build_config ------------------------------------
def check_build_config():
    print("valhalla_build_config (optional)")
    build_config = os.environ.get("VALHALLA_BUILD_CONFIG") or shutil.which("valhalla_build_config")
    if not build_config:
        skip("VALHALLA_BUILD_CONFIG not set and valhalla_build_config not on PATH")
        return
    bash = shutil.which("bash")
    if not bash:
        skip("bash not found; cannot run make_valhalla_config.sh")
        return
    env = dict(os.environ)
    env.update({
        "VALHALLA_BUILD_CONFIG": build_config,
        "TILES_TAR": "/share/valhalla/valhalla_tiles.tar",
        "SERVER_THREADS": "2",
        "MAX_CACHE_BYTES": "536870912",
        "LISTEN": "tcp://0.0.0.0:8002",
    })
    # Git Bash rewrites POSIX-looking arguments passed to Windows programs.
    env["MSYS2_ARG_CONV_EXCL"] = "*"
    env["MSYS_ARG_CONV_EXCL"] = "*"
    result = subprocess.run(
        [bash, str(ADDON / "make_valhalla_config.sh")],
        capture_output=True, text=True, env=env,
    )
    if result.returncode != 0:
        fail(f"make_valhalla_config.sh failed: {result.stderr.strip()}")
        return
    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        fail(f"generated config is not JSON: {exc}")
        return
    ok("make_valhalla_config.sh produced JSON")
    mjolnir = config.get("mjolnir", {})
    check(mjolnir.get("tile_extract") == "/share/valhalla/valhalla_tiles.tar",
          "mjolnir.tile_extract points at the share tar")
    check(mjolnir.get("tile_dir") == "", "mjolnir.tile_dir is empty (tar only)")
    check(mjolnir.get("max_cache_size") == 536870912, "mjolnir.max_cache_size is 512 MiB")
    check(mjolnir.get("global_synchronized_cache") is True,
          "mjolnir.global_synchronized_cache is true (shared budget)")
    check(mjolnir.get("concurrency") == 2, "mjolnir.concurrency is 2")
    for key in ("admin", "timezone", "traffic_extract"):
        check(mjolnir.get(key) == "", f"mjolnir.{key} is empty (no extra databases)")
    check(config.get("additional_data", {}).get("elevation") == "",
          "additional_data.elevation is empty")
    actions = config.get("loki", {}).get("actions") or []
    check(actions == ["trace_attributes", "trace_route", "locate", "status"],
          "loki.actions is limited to trace_attributes, trace_route, locate, status")
    trace = config.get("service_limits", {}).get("trace", {})
    check(trace.get("max_shape") == 16000, "service_limits.trace.max_shape is 16000")
    check(float(trace.get("max_distance", 0)) == 500000.0,
          "service_limits.trace.max_distance is 500000")
    meili = config.get("meili", {}).get("default", {})
    check(meili.get("search_radius") == 50, "meili.default.search_radius is 50")
    check(meili.get("breakage_distance") == 2000, "meili.default.breakage_distance is 2000")
    check(config.get("httpd", {}).get("service", {}).get("listen") == "tcp://0.0.0.0:8002",
          "httpd.service.listen is tcp://0.0.0.0:8002")


def main() -> int:
    print(f"Whereabouts phase 0 validation ({REPO})")
    print()
    check_store()
    print()
    if not ADDON.is_dir():
        fail("addons/valhalla_gb is missing")
    else:
        check_config()
        print()
        check_dockerfile()
        print()
        check_scripts()
        print()
    check_fixtures()
    print()
    check_powershell()
    print()
    check_build_config()
    print()
    if SKIPS:
        print(f"{len(SKIPS)} check(s) skipped")
    if FAILURES:
        print(f"{len(FAILURES)} failure(s):")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
