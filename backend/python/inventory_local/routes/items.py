"""Row reads, single-row writes and table saves."""

from fastapi import Request, Response

from inventory_domain.items import (
    create_item, delete_item, list_items, parse_batch, parse_item_create, parse_item_revision, parse_item_update,
    read_item, save_table, update_item,
)

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .transactions import in_transaction
from .responses import item_response


def item_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventories/{inventory_id}/items")
    def read_items(inventory_id: str) -> list[dict]:
        with store.transaction() as tx:
            return [item_response(item) for item in list_items(tx, inventory_id)]

    @router.post("/inventories/{inventory_id}/items", status_code=201)
    async def create(inventory_id: str, request: Request) -> dict:
        cells = parse_item_create(await read_json(request))
        return await in_transaction(store, lambda tx: item_response(create_item(tx, inventory_id, cells)))

    @router.get("/inventories/{inventory_id}/items/{item_id}")
    def read(inventory_id: str, item_id: str) -> dict:
        with store.transaction() as tx:
            return item_response(read_item(tx, inventory_id, item_id))

    @router.patch("/inventories/{inventory_id}/items/{item_id}")
    async def update(inventory_id: str, item_id: str, request: Request) -> dict:
        data = parse_item_update(await read_json(request))
        return await in_transaction(store, lambda tx: item_response(update_item(tx, inventory_id, item_id, data)))

    @router.delete("/inventories/{inventory_id}/items/{item_id}", status_code=204)
    async def remove(inventory_id: str, item_id: str, request: Request) -> Response:
        revision = parse_item_revision(await read_json(request))
        await in_transaction(store, lambda tx: delete_item(tx, inventory_id, item_id, revision))
        return Response(status_code=204)

    @router.patch("/inventories/{inventory_id}/items")
    async def save_items(inventory_id: str, request: Request) -> list[dict]:
        batch = parse_batch(await read_json(request))
        return await in_transaction(
            store, lambda tx: [item_response(item) for item in save_table(tx, inventory_id, batch)]
        )

    return router
