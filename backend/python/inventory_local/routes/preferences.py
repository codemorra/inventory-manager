"""Application settings and saved table views."""

import asyncio

from fastapi import Request

from inventory_domain.views import list_views, parse_view_update, read_view, update_view

from ..contract import ApiRouter, read_json
from ..settings import Settings
from ..sqlite import SqliteStore
from .responses import view_response
from .transactions import in_transaction


def preference_routes(settings: Settings, store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    # ``Cache-Control: no-store`` for these paths is added by the app middleware, also on errors.
    @router.get("/application-settings")
    async def read_settings() -> dict:
        return await asyncio.to_thread(settings.read_preferences)

    @router.patch("/application-settings")
    async def update_settings(request: Request) -> dict:
        body = await read_json(request)
        return await asyncio.to_thread(settings.update_preferences, body)

    @router.get("/inventory-view-preferences")
    def all_views() -> list[dict]:
        with store.transaction() as tx:
            return [view_response(view) for view in list_views(tx)]

    @router.get("/inventories/{inventory_id}/view-preferences")
    def get_view(inventory_id: str) -> dict:
        with store.transaction() as tx:
            return view_response(read_view(tx, inventory_id))

    @router.put("/inventories/{inventory_id}/view-preferences")
    async def put_view(inventory_id: str, request: Request) -> dict:
        data = parse_view_update(await read_json(request))
        return await in_transaction(store, lambda tx: view_response(update_view(tx, inventory_id, data)))

    return router
