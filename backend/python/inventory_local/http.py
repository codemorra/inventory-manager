"""HTTP entry point and loopback request checks for the Local profile."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest

from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .attachments import ManagedOriginals
from .automatic import AutomaticBackups
from .backups import BackupCatalog, create_backup
from .contract import ApiResponse, ApiRouter, error_response, install_error_handlers
from .database import Migration
from .exports import Exports
from .imports import Imports
from .paths import LocalPaths
from .relocation import StorageLocations
from .restores import Restores
from .routes import local_routes
from .runtime import RequestBarrier, Runtime, StorageOperations
from .settings import Settings
from .sqlite import SqliteStore
from .table_imports import TableImports
from .updates import UpdateChecker
from .version import application_version
from .web import docs_directory, docs_routes, documentation, serve_frontend

# Paths below an API mount. Storage relocation coordinates its own cleanup.
CLEANUP_EXEMPT = re.compile(r"/storage-locations(?:/|\Z)", re.I)
MAINTENANCE_INTERVAL = 60
logger = logging.getLogger(__name__)
NO_STORE_PATHS = re.compile(
    r"/(?:inventory-view-preferences|inventories/[^/]+/view-preferences|inventory-table-imports"
    r"|backups|backup-restores|application-settings|storage-locations)(?:/|\Z)",
    re.I,
)
# With a frontend, these API paths also answer outside the prefix, as in ``app.ts``.
OPERATIONAL_PATHS = re.compile(r"/(?:health|docs|redoc|openapi\.json)/?")
CORS_METHODS = b"DELETE,GET,HEAD,OPTIONS,PATCH,POST,PUT"
EXPOSED_HEADERS = b"X-Inventory-Generation"


class DevOrigins:
    """CORS for explicitly configured development origins, like the ``cors`` middleware of ``app.ts``.

    Placed inside the request barrier and before the Host and write checks, so it
    also answers preflight requests to any path. Writes still need the local checks.
    """

    def __init__(self, app: ASGIApp, origins: frozenset[str]):
        self.app = app
        self.origins = origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        # Node joins repeated Origin headers, which then match no allowed origin.
        origin = ", ".join(headers.getlist("origin"))
        allowed = origin in self.origins
        if scope["method"] == "OPTIONS":
            reply = [(b"vary", b"Origin, Access-Control-Request-Headers"), (b"access-control-allow-methods", CORS_METHODS)]
            if allowed:
                reply.insert(0, (b"access-control-allow-origin", origin.encode("latin-1")))
            requested = ", ".join(headers.getlist("access-control-request-headers"))
            if requested:
                reply.append((b"access-control-allow-headers", requested.encode("latin-1")))
            reply += [(b"access-control-expose-headers", EXPOSED_HEADERS), (b"content-length", b"0")]
            await send({"type": "http.response.start", "status": 200, "headers": reply})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                varied = [value.strip() for value in response.get("vary", "").split(",") if value.strip()]
                if "*" not in varied:
                    response["vary"] = ", ".join(["Origin", *(value for value in varied if value.lower() != "origin")])
                if allowed:
                    response["access-control-allow-origin"] = origin
                response["access-control-expose-headers"] = EXPOSED_HEADERS.decode()
            await send(message)

        await self.app(scope, receive, send_with_cors)


def create_app(
    port: int, api_token: str | None, paths: LocalPaths, base: LocalPaths,
    migrations: tuple[Migration, ...], frontend: Path | None = None, updates: UpdateChecker | None = None,
    dev_origins: frozenset[str] = frozenset(), docs: Path | None = None, public_port: int | None = None,
) -> FastAPI:
    """Create the Local API for an already-bound loopback port and validated database.

    ``app.state.stop`` begins an orderly shutdown; the server awaits it before it stops
    accepting connections and drains running requests.

    Args:
        paths: The prepared active locations, shared by every service and switched by a relocation.
        base: The configured locations without stored directories.
        frontend: The built frontend. Without it the API also answers without the
            ``/api`` prefix, for development clients.
        updates: The update checker; by default for the application version against GitHub.
        dev_origins: Development origins granted CORS and allowed to write with the local header.
        docs: The directory with ``openapi.json`` and ``docs-assets``.
        public_port: The host port a container publishes. Host and Origin may then also name
            ``localhost`` or ``127.0.0.1`` with that port; without it only ``127.0.0.1`` and ``port`` are valid.

    Raises:
        OSError, ValueError: The application version, API documentation or frontend is unavailable.
    """
    names = ("127.0.0.1",) if public_port is None else ("127.0.0.1", "localhost")
    authorities = {name if number == 80 else f"{name}:{number}" for name in names for number in {port, public_port or port}}
    write_origins = {f"http://{authority}" for authority in authorities} | dev_origins
    runtime = Runtime()
    version = application_version()
    updates = updates or UpdateChecker(version)
    docs = docs or docs_directory()
    document = documentation(docs / "openapi.json", version)
    if not (docs / "docs-assets").is_dir():
        raise ValueError("The API documentation assets are missing.")
    settings = Settings(paths.settings)
    locations = StorageLocations(paths, settings)
    store = SqliteStore(paths.database)
    originals = ManagedOriginals(paths.attachments, store)
    exports = Exports(store, originals, paths.temp)
    imports = Imports(store, originals, paths.temp)
    tables = TableImports(store)
    catalog = BackupCatalog(paths)
    restores = Restores(paths, catalog, migrations)
    automatic = AutomaticBackups(
        paths, catalog, settings, runtime.attempt,
        create=lambda identity: create_backup(paths, "automatic", (identity["id"], identity["created_at"])),
        on_error=lambda error: logger.error("Automatic backup work will be retried", exc_info=error),
    )

    def clean(sweep: bool) -> None:
        try:
            originals.cleanup(sweep=sweep)
        except Exception:
            logger.exception("Attachment cleanup will be retried")

    def schedule_cleanup() -> None:
        """Remove originals of committed deletions without delaying the response."""
        runtime.track(asyncio.get_running_loop().run_in_executor(None, clean, False))

    def maintain_files() -> None:
        for clean_files in (
            lambda: originals.cleanup(sweep=True), exports.cleanup, imports.cleanup, tables.cleanup, restores.cleanup,
        ):
            try:
                clean_files()
            except Exception:
                logger.exception("Managed file cleanup will be retried")

    def switch(active: LocalPaths) -> None:
        """Point the database and originals at relocated storage; the other services share ``paths``."""
        paths.assign(active)
        store.path = active.database
        originals.directory = active.attachments

    operations = StorageOperations(
        runtime, paths, migrations, restores, exports, imports, tables, base=base, locations=locations,
        cleanup=maintain_files, switch=switch,
    )

    async def maintain() -> None:
        while True:
            await asyncio.sleep(MAINTENANCE_INTERVAL)
            # Exclusive storage operations drain tracked work and skip passes meanwhile.
            if not runtime.paused and not runtime.unavailable:
                # The check waits for the tracked cleanup before it runs exclusively.
                automatic.tick()
                # Shielded, so stopping the loop leaves a running pass to the shutdown drain.
                await asyncio.shield(runtime.track(asyncio.ensure_future(asyncio.to_thread(maintain_files))))

    maintenance: asyncio.Task | None = None

    async def stop() -> None:
        """Refuse new requests and storage work, then finish automatic and exclusive work.

        Like Express once shutdown begins; idempotent. Admitted requests and streams
        continue and are drained by the server.
        """
        runtime.closing = True
        if maintenance is not None:
            maintenance.cancel()
        await automatic.stop()
        await runtime.settle()

    def close_files() -> None:
        for clean_files in (originals.cleanup, exports.cleanup, imports.cleanup):
            try:
                clean_files()
            except Exception:
                logger.exception("Attachment cleanup will be retried on startup")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal maintenance
        # Retry removals left over from a previous run before serving requests.
        await asyncio.to_thread(maintain_files)
        # Like Express, a due automatic backup completes before the server accepts requests.
        await automatic.tick()
        maintenance = asyncio.create_task(maintain())
        try:
            yield
        finally:
            # Runs after the server has drained its connections.
            await stop()
            await asyncio.gather(maintenance, return_exceptions=True)
            await asyncio.to_thread(close_files)
            await asyncio.gather(*runtime.background(), return_exceptions=True)
            store.engine.dispose()

    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None,
        default_response_class=ApiResponse, redirect_slashes=False, lifespan=lifespan,
    )
    api = local_routes(
        store, originals, exports, imports, tables, catalog, restores, operations, automatic, settings, locations,
        updates,
    )

    def operational_routes(assets: Path | None) -> ApiRouter:
        router = ApiRouter()

        @router.get("/health")
        def health() -> dict[str, str]:
            return {"status": "ok"}

        router.include_router(docs_routes(document, assets))
        return router

    # Development clients without a frontend keep their unprefixed API addresses.
    for prefix in ("/api",) if frontend is not None else ("/api", ""):
        app.include_router(operational_routes(docs / "docs-assets"), prefix=prefix)
        app.include_router(api, prefix=prefix)
    if frontend is not None:
        # Operational endpoints stay available outside the API prefix; the assets do not.
        app.include_router(operational_routes(None))
    app.state.stop = stop

    def api_path(path: str) -> str | None:
        """Return the path below the API mount, or ``None`` outside the API."""
        if path == "/api" or path.startswith("/api/"):
            return path[len("/api"):] or "/"
        return path if frontend is None else None
    install_error_handlers(app)

    @app.middleware("http")
    async def require_local_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.scope["path"]
        below = api_path(path)
        if (
            path.endswith("/") and len(path) > 1 and path != "/api/"
            and (below is not None or OPERATIONAL_PATHS.fullmatch(path))
        ):
            # Express routes ignore one trailing slash instead of redirecting.
            request.scope["path"] = path[:-1]
        # Treat duplicate authority or Origin headers as ambiguous. The custom header
        # prevents browser forms from issuing a write; CORS alone grants no write.
        host = request.headers.getlist("host")
        if len(host) != 1 or host[0] not in authorities:
            return error_response(400, "Invalid local Host.")
        # Like Express, a response reports the generation its request was dispatched with.
        generation = runtime.generation
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origins = request.headers.getlist("origin")
            if origins:
                allowed = len(origins) == 1 and origins[0] in write_origins and request.headers.getlist(
                    "x-inventory-local"
                ) == ["1"]
            else:
                authorization = request.headers.getlist("authorization")
                allowed = (
                    api_token is not None
                    and len(authorization) == 1
                    and compare_digest(authorization[0].encode(), f"Bearer {api_token}".encode())
                )
            if not allowed:
                return error_response(403, "Local write authorization required.")
            seen = request.headers.getlist("x-inventory-generation")
            if seen and seen != [generation]:
                return error_response(
                    409,
                    {
                        "code": "application_data_changed",
                        "message": "The application data has changed. Reload before editing.",
                    },
                    headers={"X-Inventory-Generation": generation},
                )
        response = await call_next(request)
        response.headers["X-Inventory-Generation"] = generation
        below = api_path(request.scope["path"])
        if request.method not in {"GET", "HEAD", "OPTIONS"} and below is not None and not CLEANUP_EXEMPT.match(below):
            # Deletions, cascades and row saves may have released originals; the
            # pass also runs after failures, as Express does on every finished response.
            schedule_cleanup()
        if below is not None and NO_STORE_PATHS.match(below) and not getattr(request.state, "body_rejected", False):
            # Express sets this before routing, so every API response on these paths
            # carries it, except body parser failures that occur earlier.
            response.headers["Cache-Control"] = "no-store"
        return response

    if dev_origins:
        app.add_middleware(DevOrigins, origins=frozenset(dev_origins))
    # Added last, so it wraps the request checks above.
    app.add_middleware(RequestBarrier, runtime=runtime)

    if frontend is not None:
        # After all API routes, so they keep precedence.
        serve_frontend(app, frontend, lambda path: path == "/api" or path.startswith("/api/"))
    return app
