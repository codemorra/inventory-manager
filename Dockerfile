FROM node:24-bookworm-slim AS node-base

FROM node-base AS frontend-build
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY package.json /build/package.json
COPY scripts/generate-app-version.mjs /build/scripts/generate-app-version.mjs
COPY LICENSE /build/LICENSE
COPY assets/icons/app-logo.svg /build/assets/icons/app-logo.svg
COPY frontend/ ./
ENV VITE_API_BASE_URL=/api
# Type checking, including the tests that need other parts of the repository, belongs to the verify workflow.
RUN npm run prebuild && npx vite build

# Debian 13 with the interpreter version the project is locked and tested with.
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS python-base

FROM python-base AS python-dependencies
COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /build/backend/python
COPY backend/python/pyproject.toml backend/python/uv.lock ./
RUN uv sync --locked --extra local --no-install-project

FROM python-base AS runtime
# The update check uses the system certificate store.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# The source layout is kept: the backend finds the version, migrations and API documents relative to itself.
WORKDIR /app/backend/python
COPY --from=python-dependencies /opt/venv /opt/venv
COPY package.json /app/package.json
COPY backend/drizzle/ /app/backend/drizzle/
COPY backend/src/openapi.json /app/backend/src/openapi.json
COPY backend/src/docs-assets/ /app/backend/src/docs-assets/
COPY backend/python/inventory_domain/ ./inventory_domain/
COPY backend/python/inventory_local/ ./inventory_local/
COPY --from=frontend-build /build/frontend/dist/ /app/frontend/dist/
COPY LICENSE /app/LICENSE
RUN /opt/venv/bin/python -m compileall -q inventory_domain inventory_local \
    && groupadd --gid 10001 inventory-manager \
    && useradd --uid 10001 --gid 10001 --create-home \
        --home-dir /home/inventory-manager --shell /usr/sbin/nologin inventory-manager \
    && install -d -o 10001 -g 10001 -m 0755 /app/InventoryData
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    INVENTORY_HOST=0.0.0.0 \
    INVENTORY_PORT=8000 \
    INVENTORY_PUBLIC_PORT=8000 \
    INVENTORY_DATA_DIR=/app/InventoryData \
    INVENTORY_FRONTEND_DIR=/app/frontend/dist
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "inventory_local"]
