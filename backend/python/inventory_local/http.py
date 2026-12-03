"""HTTP entry point and loopback request checks for the Local profile."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from secrets import compare_digest
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .persistence import InventoryStore, LocalError
from .routes import local_routes


def create_app(
    port: int, state: str, api_token: str | None, root: Path, frontend: Path | None = None,
) -> FastAPI:
    """Create the Local API for an already-bound loopback port and validated database."""
    authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
    origin = f"http://{authority}"
    generation = str(uuid4())
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(local_routes(root, InventoryStore(root / "data" / "inventory.db")))

    @app.exception_handler(LocalError)
    async def local_error(request: Request, error: LocalError) -> JSONResponse:
        return JSONResponse({"detail": error.detail}, status_code=error.status)

    @app.middleware("http")
    async def require_local_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Treat duplicate authority or Origin headers as ambiguous. The custom header
        # prevents browser forms from issuing a write, and we never grant CORS.
        if request.headers.getlist("host") != [authority]:
            return JSONResponse({"detail": "Invalid local Host."}, status_code=400)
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
                return JSONResponse({"detail": "Local write authorization required."}, status_code=403)
            seen = request.headers.getlist("x-inventory-generation")
            if seen and seen != [generation]:
                return JSONResponse(
                    {"detail": {
                        "code": "application_data_changed",
                        "message": "The application data has changed. Reload before editing.",
                    }},
                    status_code=409,
                    headers={"X-Inventory-Generation": generation},
                )
        response = await call_next(request)
        response.headers["X-Inventory-Generation"] = generation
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
