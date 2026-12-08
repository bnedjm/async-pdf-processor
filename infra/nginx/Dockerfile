# syntax=docker/dockerfile:1.7
# Edge image: nginx with the frontend build baked in (docs/02, M8).
# Build context: the repository root (see Dockerfile.dockerignore: only frontend sources).

FROM node:22.23-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.28-alpine
# The base image lags Alpine's security fixes (trivy found fixable HIGH/CRITICAL CVEs in
# M9). The edge has no use for curl (its health check uses busybox wget): remove it and
# its libraries, and take the fixed versions of everything else.
USER root
# hadolint ignore=DL3017
RUN apk del --no-cache curl && apk upgrade --no-cache
USER 101
COPY --from=build /app/dist /usr/share/nginx/html
COPY infra/nginx/snippets /etc/nginx/snippets
COPY infra/nginx/default.conf.template /etc/nginx/templates/default.conf.template
