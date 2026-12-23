# Sync server. The build context is the repository root:
#   docker build -f deploy/sync-server/Dockerfile .
# Builds with BuildKit and with the classic builder, so it uses no BuildKit-only syntax.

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
RUN uv sync --locked --extra server --no-install-project

FROM python-base AS runtime
WORKDIR /app
COPY --from=python-dependencies /opt/venv /opt/venv
COPY backend/python/inventory_domain/ ./inventory_domain/
COPY backend/python/inventory_server/ ./inventory_server/
COPY LICENSE ./
# The checkout's file modes depend on the umask of its user; the server's user must be able to read the sources.
# New volumes take owner and mode of the /srv directories: only the server reads the data and the backups.
RUN chmod -R a+rX /app \
    && /opt/venv/bin/python -m compileall -q inventory_domain inventory_server \
    && groupadd --gid 10001 inventory-sync \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin inventory-sync \
    && install -d -o 10001 -g 10001 -m 0700 /srv/sync /srv/backups
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    INVENTORY_HOST=0.0.0.0 \
    INVENTORY_PORT=8000 \
    INVENTORY_DATA_DIR=/srv/sync \
    INVENTORY_BACKUP_DIRECTORY=/srv/backups
USER 10001:10001
EXPOSE 8000
# The certificate names the public host, not 127.0.0.1, so it is not verified here. The start period covers the
# backup a start writes before it upgrades the database.
HEALTHCHECK --interval=30s --timeout=10s --start-period=10m --retries=3 CMD ["python", "-c", "import http.client as h, os, ssl, sys; a = ('127.0.0.1', int(os.environ['INVENTORY_PORT'])); c = h.HTTPSConnection(*a, timeout=5, context=ssl._create_unverified_context()) if 'INVENTORY_TLS_CERT_FILE' in os.environ else h.HTTPConnection(*a, timeout=5); c.request('GET', '/health/ready'); sys.exit(c.getresponse().status != 200)"]
# Arguments are an operator command: docker compose run --rm sync account list
ENTRYPOINT ["python", "-m", "inventory_server.sync"]
