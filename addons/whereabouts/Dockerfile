# Whereabouts add-on image.
#
# Built on top of the valhalla-scripted image so the embedded Valhalla
# routing/map-matching service ships in the same container (Whereabouts 2.0 merged
# the former `valhalla_gb` add-on in). The Supervisor builds with
# `--build-arg BUILD_FROM=<build_from>` taken from build.yaml for each
# architecture; the default below keeps a plain `docker build` working.
ARG BUILD_FROM=ghcr.io/valhalla/valhalla-scripted:3.9.3

FROM --platform=$BUILDPLATFORM node:22-slim AS frontend
WORKDIR /build
# package-lock.json makes `npm ci` reproducible; the lockfile pins every platform's
# optional esbuild/rollup binary, so the Linux build stage installs the right ones
# regardless of what the developer's host installed.
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
# Relative asset paths for HAOS Ingress are configured in vite.config (base: "./").
RUN npm run build

FROM ${BUILD_FROM}
ARG TARGETARCH

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    LANG=C.UTF-8

WORKDIR /app

# Runtime dependencies, then the backend's Python requirements. Install through
# whichever package manager the base provides so python3, pip, tzdata, zstd,
# curl and ca-certificates are all present regardless of the base image.
# `--break-system-packages` keeps the install working on distros that mark the
# system Python as externally managed; it is accepted (and harmless) on others.
COPY requirements.txt ./
RUN set -eux; \
    if command -v apk >/dev/null 2>&1; then \
        apk add --no-cache python3 py3-pip tzdata zstd curl ca-certificates; \
    elif command -v apt-get >/dev/null 2>&1; then \
        apt-get update; \
        apt-get install -y --no-install-recommends python3 python3-pip tzdata zstd curl ca-certificates; \
        rm -rf /var/lib/apt/lists/*; \
    else \
        echo "no supported package manager (apk/apt-get)" >&2; exit 1; \
    fi; \
    python3 -m pip install --no-cache-dir --break-system-packages -r requirements.txt

# go-pmtiles (extracts PMTiles for the route map; required by valhalla-scripted
# image) per architecture. TARGETARCH is buildkit's ("amd64"/"arm64"); when a
# plain `docker build` is used it is unset, so fall back to `uname -m`
# ("x86_64"/"aarch64") and normalise both to the release's naming.
# https://github.com/protomaps/go-pmtiles/releases
ARG PMTILES_VERSION=1.31.2
RUN set -eux; \
    arch="${TARGETARCH:-$(uname -m)}"; \
    case "${arch}" in \
      amd64|x86_64) \
        pmtiles_arch="x86_64"; \
        expected_sha="3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f" ;; \
      arm64|aarch64) \
        pmtiles_arch="arm64"; \
        expected_sha="f8bd47e7ea866863489cad588fbaf2f31f42e5821f7a03f009b3769f05801cb1" ;; \
      *) echo "unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/protomaps/go-pmtiles/releases/download/v${PMTILES_VERSION}/go-pmtiles_${PMTILES_VERSION}_Linux_${pmtiles_arch}.tar.gz"; \
    tmp="$(mktemp -d)"; \
    cd "${tmp}"; \
    curl -fsSL -o go-pmtiles.tar.gz "${url}"; \
    echo "${expected_sha}  go-pmtiles.tar.gz" | sha256sum -c -; \
    tar -xzf go-pmtiles.tar.gz; \
    mv "${tmp}/pmtiles" /usr/local/bin/pmtiles; \
    chmod 0755 /usr/local/bin/pmtiles; \
    rm -rf "${tmp}"; \
    pmtiles version; \
    ls -la /usr/local/bin/pmtiles

COPY backend ./backend
COPY --from=frontend /build/dist ./static
COPY run.sh /run.sh
RUN chmod a+x /run.sh

LABEL \
  io.hass.name="Whereabouts" \
  io.hass.description="Self-hosted Life360 alternative with road-accurate Valhalla map matching" \
  io.hass.type="addon" \
  io.hass.version="2.0.2"

# Ingress UI (8099) stays internal to the Supervisor network; only the ingest listener
# (8125) is a declared host port in config.yaml.
EXPOSE 8099 8125

ENTRYPOINT ["/run.sh"]
CMD []
