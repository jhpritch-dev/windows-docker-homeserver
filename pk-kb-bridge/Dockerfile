# pk-kb-bridge -- build context RECONSTRUCTED 2026-09-02.
#
# The 1.0 image had no build context on disk and no revision label. Layer commands come from
# `docker image history --no-trunc pk-kb-bridge:1.0`; pk_kb_bridge.py was extracted byte-exact
# from the running container. httpx was already pinned in the original build line.
#
# This container mounts F:\Documents\AI_Cloud\inhouse read-only. Nothing from that mount is
# baked into the image -- the build context is this directory only.
FROM python:3.12.12-slim

RUN pip install --no-cache-dir httpx==0.27.2

WORKDIR /app
COPY pk_kb_bridge.py /app/pk_kb_bridge.py

ARG BIFROST_COMMIT=unknown
LABEL org.opencontainers.image.revision="${BIFROST_COMMIT}" \
      org.opencontainers.image.source="https://github.com/jhpritch-dev/windows-docker-homeserver" \
      org.opencontainers.image.title="pk-kb-bridge"

CMD ["python", "-u", "/app/pk_kb_bridge.py"]
