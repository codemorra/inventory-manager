"""Storage locations, ported from ``routes/storage.ts``."""

import asyncio

from fastapi import Request

from ..contract import ApiRouter, read_json
from ..relocation import StorageLocations
from ..runtime import StorageOperations


def storage_routes(locations: StorageLocations, operations: StorageOperations) -> ApiRouter:
    router = ApiRouter()

    # ``Cache-Control: no-store`` for these paths is added by the app middleware, also on errors.
    @router.get("/storage-locations")
    async def read_locations() -> dict:
        return await asyncio.to_thread(locations.read)

    @router.put("/storage-locations")
    async def relocate(request: Request) -> dict:
        body = await read_json(request)
        return await operations.relocate(body, request.scope)

    @router.delete("/storage-locations")
    async def cancel(request: Request) -> dict:
        body = await read_json(request)
        return await asyncio.to_thread(locations.cancel, body)

    return router
