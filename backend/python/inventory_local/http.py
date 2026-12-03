"""HTTP entry point and loopback request checks for the Local profile."""

from collections.abc import Awaitable, Callable
from secrets import compare_digest

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response


def create_app(port: int, state: str, api_token: str | None) -> FastAPI:
    """Create the Local API for an already-bound loopback port and validated database."""
    authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
    origin = f"http://{authority}"
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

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
        return await call_next(request)

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "profile": "local", "database": state}

    return app
