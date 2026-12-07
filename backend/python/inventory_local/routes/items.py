"""Row reads and table saves."""

import asyncio

from fastapi import Request

from inventory_domain.items import list_items, parse_batch, save_table

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .responses import item_response


def item_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventories/{inventory_id}/items")
    def read_items(inventory_id: str) -> list[dict]:
        with store.transaction() as tx:
            return [item_response(item) for item in list_items(tx, inventory_id)]

    @router.patch("/inventories/{inventory_id}/items")
    async def save_items(inventory_id: str, request: Request) -> list[dict]:
        batch = parse_batch(await read_json(request))

        def save() -> list[dict]:
            with store.transaction(write=True) as tx:
                return [item_response(item) for item in save_table(tx, inventory_id, batch)]

        return await asyncio.to_thread(save)

    return router
