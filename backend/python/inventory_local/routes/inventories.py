"""Inventory metadata routes and the configuration editor."""

from fastapi import Request

from inventory_domain.editor import parse_draft, save_draft
from inventory_domain.inventories import (
    create_inventory, parse_inventory_create, parse_inventory_update, require_inventory, update_inventory,
)

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .transactions import in_transaction
from .responses import configuration_response, inventory_response


def inventory_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventories")
    def list_inventories() -> list[dict]:
        with store.transaction() as tx:
            return [inventory_response(inventory) for inventory in tx.inventories.list()]

    @router.post("/inventories", status_code=201)
    async def create(request: Request) -> dict:
        data = parse_inventory_create(await read_json(request))
        return await in_transaction(store, lambda tx: inventory_response(create_inventory(tx, data)))

    @router.get("/inventories/{inventory_id}")
    def get_inventory(inventory_id: str) -> dict:
        with store.transaction() as tx:
            return inventory_response(require_inventory(tx, inventory_id))

    @router.patch("/inventories/{inventory_id}")
    async def update(inventory_id: str, request: Request) -> dict:
        data = parse_inventory_update(await read_json(request))
        return await in_transaction(
            store, lambda tx: inventory_response(update_inventory(tx, inventory_id, data))
        )

    @router.get("/inventories/{inventory_id}/configuration")
    def configuration(inventory_id: str) -> dict:
        with store.transaction() as tx:
            inventory = require_inventory(tx, inventory_id)
            return configuration_response(inventory, tx.fields.list(inventory_id))

    @router.patch("/inventories/{inventory_id}/configuration")
    async def save_configuration(inventory_id: str, request: Request) -> dict:
        draft = parse_draft(await read_json(request))
        return await in_transaction(store, lambda tx: configuration_response(*save_draft(tx, inventory_id, draft)))

    return router
