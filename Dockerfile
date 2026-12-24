# syntax=docker/dockerfile:1

# Multi-arch image: linux/amd64, linux/arm64 (Apple Silicon, Pi 3/4/5),
# linux/arm/v7 and linux/arm/v6 (older Raspberry Pi models) are all
# covered by the official python:*-alpine base, which replaces the former
# separate Dockerfile.pi.
ARG PYTHON_VERSION=3.13

FROM python:${PYTHON_VERSION}-alpine AS builder

WORKDIR /src

# Install the (pure-Python) runtime dependencies first so this layer is
# reused unless requirements.txt changes.
COPY requirements.txt ./
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# Then install the application itself from its packaging configuration.
# `pip check` guards against requirements.txt drifting from pyproject.toml.
COPY pyproject.toml README.md LICENSE ./
COPY noisy ./noisy
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps . \
    && /opt/venv/bin/pip check

FROM python:${PYTHON_VERSION}-alpine

ARG PYTHON_VERSION
LABEL org.opencontainers.image.title="noisy" \
      org.opencontainers.image.description="A simple random HTTP/DNS traffic noise generator" \
      org.opencontainers.image.source="https://github.com/KyryloPikhno/noisy" \
      org.opencontainers.image.url="https://github.com/1tayH/noisy" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.authors="Itay Hury" \
      org.opencontainers.image.version="1.0.0" \
      org.opencontainers.image.base.name="docker.io/library/python:${PYTHON_VERSION}-alpine"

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
