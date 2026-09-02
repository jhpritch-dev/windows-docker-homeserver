# paperless-kb-bridge:1.2
# Reconstructed from `docker image history paperless-kb-bridge:1.0`, which showed exactly:
#   WORKDIR /app ; RUN pip install httpx --no-cache-dir ; COPY paperless_kb_bridge.py . ;
#   CMD ["python","paperless_kb_bridge.py"]
# The 1.0 image had no build context on disk, so this Dockerfile is written to match it rather
# than to change it -- the only intended difference between 1.0 and 1.1 is the source file.
#
# 2026-09-02 (1.1 -> 1.2), provenance pass:
#   * httpx pinned to 0.28.1, the version the RUNNING 1.1 container resolved to. It was
#     previously unpinned, so any rebuild would silently pick up whatever httpx was current --
#     the image would drift from the one under test without the tag ever changing.
#   * revision label added so image_source_in_git can trace this image back to a commit.
# paperless_kb_bridge.py is unchanged and already matched the running container byte-for-byte.
FROM python:3.12.13
WORKDIR /app
RUN pip install httpx==0.28.1 --no-cache-dir
COPY paperless_kb_bridge.py .

ARG BIFROST_COMMIT=unknown
LABEL org.opencontainers.image.revision="${BIFROST_COMMIT}" \
      org.opencontainers.image.source="https://github.com/jhpritch-dev/windows-docker-homeserver" \
      org.opencontainers.image.title="paperless-kb-bridge"

CMD ["python", "paperless_kb_bridge.py"]
