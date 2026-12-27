# syntax=docker/dockerfile:1

# Multi-arch image: linux/amd64, linux/arm64 (Apple Silicon, Pi 3/4/5),
# linux/arm/v7 and linux/arm/v6 (older Raspberry Pi models) are all
# covered by the official python:*-alpine base, which replaces the former
# separate Dockerfile.pi.
#
# The base image is pinned by digest (the multi-platform index), so a build
# does not depend on the day it runs; Dependabot keeps the digest current
# (.github/dependabot.yml). This is the only line that names the image: both
# stages below start from it.
FROM python:3.14-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193 AS base

FROM base AS builder

WORKDIR /src

# Install the locked dependencies first, so this layer is reused unless a
# lock file changes. Both files are generated from pyproject.toml and pin
# every package by version and hash: requirements.txt holds the runtime
# dependencies, which go into the virtual environment that ships, and
# requirements-build.txt the build backend, which stays in this stage.
COPY requirements.txt requirements-build.txt ./
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip install --no-cache-dir --root-user-action=ignore --require-hashes -r requirements-build.txt

# Then build the application and install it without network access: nothing
# that is not locked can be downloaded, and the install fails if
# requirements.txt no longer satisfies the dependencies that pyproject.toml
# declares.
COPY pyproject.toml README.md LICENSE ./
COPY noisy ./noisy
RUN pip wheel --no-cache-dir --no-index --no-build-isolation --no-deps --wheel-dir /tmp/wheels . \
    && /opt/venv/bin/pip install --no-cache-dir --no-index /tmp/wheels/noisy-*.whl \
    && /opt/venv/bin/pip check

FROM base

# base.name repeats the tag of the FROM line at the top: change them together.
LABEL org.opencontainers.image.title="noisy" \
      org.opencontainers.image.description="A simple random HTTP/DNS traffic noise generator" \
      org.opencontainers.image.source="https://github.com/KyryloPikhno/Noisy" \
      org.opencontainers.image.url="https://github.com/KyryloPikhno/Noisy" \
      org.opencontainers.image.documentation="https://github.com/KyryloPikhno/Noisy#readme" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.authors="Kyrylo Pikhno" \
      org.opencontainers.image.version="1.0.0" \
      org.opencontainers.image.base.name="docker.io/library/python:3.14-alpine"

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY config.json ./config.json

# Dedicated non-root user; numeric UID so `runAsNonRoot`-style checks
# and `docker run --user` audits work without a passwd lookup.
RUN addgroup -S -g 65532 noisy && adduser -S -H -u 65532 -G noisy noisy
USER 65532:65532

# The app logs to stderr and writes nothing (unless --log-file is used, which
# needs a writable mount), so the container works with --read-only and no
# writable mounts. SIGTERM is handled by the app itself (clean shutdown), so
# no init shim is needed.
ENTRYPOINT ["noisy"]
CMD ["--config", "/app/config.json"]
