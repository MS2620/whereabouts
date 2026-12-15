ARG VALHALLA_IMAGE=ghcr.io/valhalla/valhalla-scripted:3.9.3
FROM ${VALHALLA_IMAGE}

# The add-on is a thin wrapper around the upstream Valhalla scripted image.
# That image already ships valhalla_service, valhalla_build_config, curl, jq
# and python3; we add only the two scripts that validate the pre-built tile
# extract and generate the lean runtime configuration.
ARG BUILD_ARCH=amd64
RUN if [ "${BUILD_ARCH}" != "amd64" ]; then \
      echo "valhalla_gb is supported on amd64 only (got ${BUILD_ARCH})" >&2; \
      exit 1; \
    fi

# Fail the add-on build early if the base image layout changes.
RUN command -v valhalla_service >/dev/null \
 && command -v valhalla_build_config >/dev/null \
 && command -v curl >/dev/null \
 && command -v python3 >/dev/null

COPY run.sh /opt/whereabouts/run.sh
COPY make_valhalla_config.sh /opt/whereabouts/make_valhalla_config.sh
RUN chmod 0755 /opt/whereabouts/run.sh /opt/whereabouts/make_valhalla_config.sh

# Container-internal only: config.yaml intentionally has no ports mapping.
EXPOSE 8002

HEALTHCHECK --start-period=20s --interval=30s --timeout=5s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8002/status >/dev/null || exit 1

ENTRYPOINT ["/opt/whereabouts/run.sh"]
CMD []
