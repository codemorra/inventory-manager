"""HTTP application of the Sync and Full profiles.

Until authentication exists (branch 07) the application registers liveness and readiness only; every
other path answers 404 like an unknown route. Local system routes never exist here.
"""

from typing import Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .health import Check, OK, run_checks

Profile = Literal["sync", "full"]


def create_app(profile: Profile, checks: tuple[Check, ...]) -> FastAPI:
    """Create the application for ``profile``; both profiles share the same routes in this stage."""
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

    return app
