# syntax=docker/dockerfile:1.7
# One image for both roles: `python -m app api` and `python -m app worker`.
# Base images are pinned to exact versions; Dependabot proposes updates (and digests).

ARG PYTHON_VERSION=3.12.13

# ---- build: resolve dependencies from the lockfile into a venv -------------------
FROM python:${PYTHON_VERSION}-slim-trixie AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
RUN pip install "uv==0.9.*"
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app
RUN uv sync --frozen --no-dev --no-editable

# ---- runtime: minimal, non-root, read-only-rootfs compatible ----------------------
FROM python:${PYTHON_VERSION}-slim-trixie AS runtime
LABEL org.opencontainers.image.source="https://github.com/bnedjm/async-pdf-processor" \
      org.opencontainers.image.title="async-pdf-processor" \
      org.opencontainers.image.licenses="Proprietary"
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    WORKER_HEARTBEAT_FILE=/tmp/worker-heartbeat
# Pull Debian security fixes published after the base image was built.
# hadolint ignore=DL3008,DL3005
RUN apt-get update \
 && apt-get -y --no-install-recommends upgrade \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /nonexistent --shell /usr/sbin/nologin app \
 && mkdir -p /spool && chown 10001:10001 /spool && chmod 0700 /spool
COPY --from=build --chown=root:root /opt/venv /opt/venv
USER 10001:10001
WORKDIR /srv
EXPOSE 8000 9100
# /tmp must be writable (tmpfs in compose); /spool holds upload spool files (a volume
# in compose, owned by the app user via this image directory); the rest is read-only.
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-m", "app", "healthcheck", "api"]
ENTRYPOINT ["python", "-m", "app"]
CMD ["api"]
