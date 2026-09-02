# bifrost-aio-sandbox (container: bifrost-execsvc) -- build context RECONSTRUCTED 2026-09-02.
#
# This is the highest-value of the four to make traceable, because it EXECUTES submitted code.
# An unrebuildable sandbox is one nobody can audit or patch. Layer commands come from
# `docker image history --no-trunc bifrost-aio-sandbox:v5`; app.py was extracted byte-exact
# from the running container and the six vendored wheels were copied out of the image itself
# (sha256 verified identical, 1.7 MB total) so the pip layer stays fully offline -- no index,
# no network, no version drift at build time.
FROM python:3.11.15-slim

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin svc

COPY vendor/ /opt/execsvc-vendor/
RUN pip install --no-index --no-cache-dir --find-links=/opt/execsvc-vendor pytest \
 && python -c "import pytest; print('pytest', pytest.__version__)"

WORKDIR /app
COPY --chown=svc:svc app.py /app/app.py
RUN chmod 0755 /app/app.py

ARG BIFROST_COMMIT=unknown
LABEL org.opencontainers.image.revision="${BIFROST_COMMIT}" \
      org.opencontainers.image.source="https://github.com/jhpritch-dev/windows-docker-homeserver" \
      org.opencontainers.image.title="bifrost-aio-sandbox"

USER svc
EXPOSE 8000
CMD ["python", "/app/app.py"]
