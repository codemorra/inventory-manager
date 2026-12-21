"""HTTP application of the Sync server.

The server serves liveness, readiness and the API under ``/api/`` (``http`` conventions); every other
path answers 404 like an unknown route, and Local system routes never exist here. Forwarded client
addresses and schemes are taken only from the configured trusted proxies; every other forwarded
header is ignored.
"""

from typing import Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .api import Access, device_router, install_device_errors
from .health import Check, OK, run_checks
from .http import ApiHeaders, HttpsOnly, install_errors
from .transfers import install_file_errors

Profile = Literal["sync"]


def create_app(
    profile: Profile, checks: tuple[Check, ...], access: Access, trusted_proxies: tuple[str, ...] = (),
    https_only: bool = False,
) -> FastAPI:
    """Create the application for ``profile``.

    Args:
        access: Database, originals, transfer slots and limiters of the device API.
        trusted_proxies: IP addresses and networks whose ``X-Forwarded-For``/``X-Forwarded-Proto`` are used.
        https_only: Refuse API requests not forwarded as ``https`` (plain listener behind proxies).
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        results = run_checks(checks)
        passed = all(result == OK for result in results.values())
        return JSONResponse(
            {"status": "ready" if passed else "unavailable", "profile": profile, "checks": results},
            status_code=200 if passed else 503, headers={"Cache-Control": "no-store"},
        )

    app.include_router(device_router(access))
    install_errors(app)
    install_device_errors(app)
    install_file_errors(app)
    app.add_middleware(ApiHeaders)
    if https_only:
        app.add_middleware(HttpsOnly)
    # Added last, so it runs first: the scheme and client address seen inside are the forwarded ones.
    if trusted_proxies:
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=list(trusted_proxies))
    return app
