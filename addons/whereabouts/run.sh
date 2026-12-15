#!/bin/sh
# Add-on entrypoint. Home Assistant mounts the add-on's persistent /data directory here
# (options.json arrives there too); create it defensively so a bare `docker run` with no
# volume still boots on a fresh DB.
set -e
mkdir -p /data
cd /app 2>/dev/null || true

# Alpine (the Supervisor base image) installs Python as python3 only; Debian-based
# images provide both. Resolve the interpreter instead of assuming one name.
if command -v python3 >/dev/null 2>&1; then
  PYTHON=python3
elif command -v python >/dev/null 2>&1; then
  PYTHON=python
else
  echo "whereabouts: no python interpreter found in image" >&2
  exit 1
fi

# The HA base's s6 init clears the environment, including SUPERVISOR_TOKEN.
# Restore it for the backend when available. Slim images inherit it directly.
if command -v with-contenv >/dev/null 2>&1; then
  exec with-contenv "$PYTHON" -m backend.main
fi
exec "$PYTHON" -m backend.main
