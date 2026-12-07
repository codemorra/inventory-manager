"""HTTP entry point and loopback request checks for the Local profile."""

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from secrets import compare_digest
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .contract import ApiResponse, error_response, install_error_handlers
from .routes import local_routes
from .sqlite import SqliteStore

VIEW_PATHS = re.compile(r"/api/(?:inventory-view-preferences|inventories/[^/]+/view-preferences)(?:/|\Z)", re.I)


def create_app(
    port: int, state: str, api_token: str | None, root: Path, frontend: Path | None = None,
) -> FastAPI:
    """Create the Local API for an already-bound loopback port and validated database."""
    authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
    origin = f"http://{authority}"
    generation = str(uuid4())
    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None,
        default_response_class=ApiResponse, redirect_slashes=False,
    )
    app.include_router(local_routes(root, SqliteStore(root / "data" / "inventory.db")))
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
        if VIEW_PATHS.match(request.scope["path"]) and not getattr(request.state, "body_rejected", False):
            # Express sets this before routing, so every API response on these paths
            # carries it, except body parser failures that occur earlier.
            response.headers["Cache-Control"] = "no-store"
        return response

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
