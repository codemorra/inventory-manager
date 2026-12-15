"""HTTP entry point and loopback request checks for the Local profile."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .attachments import ManagedOriginals
from .automatic import AutomaticBackups
from .backups import BackupCatalog, create_backup
from .contract import ApiResponse, error_response, install_error_handlers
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

# Storage relocation coordinates its own cleanup.
CLEANUP_EXEMPT = re.compile(r"/api/storage-locations(?:/|\Z)", re.I)
MAINTENANCE_INTERVAL = 60
logger = logging.getLogger(__name__)
NO_STORE_PATHS = re.compile(
    r"/api/(?:inventory-view-preferences|inventories/[^/]+/view-preferences|inventory-table-imports"
    r"|backups|backup-restores|application-settings|storage-locations)(?:/|\Z)",
    re.I,
)


def create_app(
    port: int, state: str, api_token: str | None, paths: LocalPaths, base: LocalPaths,
    migrations: tuple[Migration, ...], frontend: Path | None = None, updates: UpdateChecker | None = None,
) -> FastAPI:
    """Create the Local API for an already-bound loopback port and validated database.

    ``app.state.stop`` begins an orderly shutdown; the server awaits it before it stops
    accepting connections and drains running requests.

    Args:
        paths: The prepared active locations, shared by every service and switched by a relocation.
        base: The configured locations without stored directories.
        updates: The update checker; by default for the application version against GitHub.

    Raises:
        OSError, ValueError: The application version or the packaged frontend is unavailable.
    """
    authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
    origin = f"http://{authority}"
    runtime = Runtime()
    updates = updates or UpdateChecker(application_version())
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
    app.include_router(local_routes(
        store, originals, exports, imports, tables, catalog, restores, operations, automatic, settings, locations,
        updates,
    ))
    app.state.stop = stop
    install_error_handlers(app)

    @app.middleware("http")
    async def require_local_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.scope["path"]
        if path.startswith("/api/") and len(path) > len("/api/") and path.endswith("/"):
            # Express routes ignore one trailing slash instead of redirecting.
            request.scope["path"] = path[:-1]
        # Treat duplicate authority or Origin headers as ambiguous. The custom header
        # prevents browser forms from issuing a write, and we never grant CORS.
        if request.headers.getlist("host") != [authority]:
            return error_response(400, "Invalid local Host.")
        # Like Express, a response reports the generation its request was dispatched with.
        generation = runtime.generation
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origins = request.headers.getlist("origin")
            if origins:
                allowed = origins == [origin] and request.headers.getlist(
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
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"} and request.scope["path"].startswith("/api/")
            and not CLEANUP_EXEMPT.match(request.scope["path"])
        ):
            # Deletions, cascades and row saves may have released originals; the
            # pass also runs after failures, as Express does on every finished response.
            schedule_cleanup()
        if NO_STORE_PATHS.match(request.scope["path"]) and not getattr(request.state, "body_rejected", False):
            # Express sets this before routing, so every API response on these paths
            # carries it, except body parser failures that occur earlier.
            response.headers["Cache-Control"] = "no-store"
        return response

    # Added last, so it wraps the request checks above.
    app.add_middleware(RequestBarrier, runtime=runtime)

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "profile": "local", "database": state}

    if frontend is not None:
        index = frontend / "index.html"
        if not index.is_file():
            raise ValueError("The packaged frontend index is missing.")
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

        @app.api_route("/", methods=["GET", "HEAD"])
        @app.api_route("/settings", methods=["GET", "HEAD"])
        @app.api_route("/inventories/{inventory_id}/items", methods=["GET", "HEAD"])
        @app.api_route("/inventories/{inventory_id}/fields", methods=["GET", "HEAD"])
        def frontend_page() -> FileResponse:
            return FileResponse(index, headers={
                "Cache-Control": "no-cache",
                "Content-Security-Policy": (
                    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
            })

    return app
