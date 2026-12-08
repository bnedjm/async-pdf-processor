# syntax=docker/dockerfile:1.7
# Edge image: nginx with the frontend build baked in (docs/02, M8).
# Build context: the repository root (see Dockerfile.dockerignore: only frontend sources).

FROM node:22.23-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# nginx/nginx-unprivileged, the maintained successor of nginxinc/nginx-unprivileged
# (archived; its tags stopped getting fixes in 2026-10), on the stable 1.30 line.
FROM nginx/nginx-unprivileged:1.30-alpine
# Take Alpine's security fixes, which the base image can lag. The edge has no use for
# curl (its health check uses busybox wget): remove it with its libraries if present.
USER root
# hadolint ignore=DL3017
RUN if apk info -e curl >/dev/null; then apk del --no-cache curl; fi \
    && apk upgrade --no-cache
USER 101
COPY --from=build /app/dist /usr/share/nginx/html
COPY infra/nginx/snippets /etc/nginx/snippets
COPY infra/nginx/default.conf.template /etc/nginx/templates/default.conf.template
