"""Manual update checks, independent of inventory data and preferences."""

from fastapi import Response

from ..contract import ApiRouter
from ..updates import UpdateChecker


def update_routes(updates: UpdateChecker) -> ApiRouter:
    router = ApiRouter()

    @router.get("/application-update")
    async def check(response: Response) -> dict:
        # Like Express, only the route sets the header; unknown subpaths answer without it.
        response.headers["Cache-Control"] = "no-store"
        return await updates.check()

    return router
