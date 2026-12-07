"""Inventory, group and field reads."""

from inventory_domain.inventories import list_fields, require_inventory

from ..contract import ApiRouter
from ..sqlite import SqliteStore
from .responses import field_response, group_response, inventory_response


def inventory_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventories")
    def list_inventories() -> list[dict]:
        with store.transaction() as tx:
            return [inventory_response(inventory) for inventory in tx.inventories.list()]

    @router.get("/inventories/{inventory_id}")
    def get_inventory(inventory_id: str) -> dict:
        with store.transaction() as tx:
            return inventory_response(require_inventory(tx, inventory_id))

    @router.get("/inventories/{inventory_id}/fields")
    def read_fields(inventory_id: str) -> list[dict]:
        with store.transaction() as tx:
            return [field_response(field) for field in list_fields(tx, inventory_id)]

    @router.get("/inventories/{inventory_id}/configuration")
    def configuration(inventory_id: str) -> dict:
        with store.transaction() as tx:
            inventory = require_inventory(tx, inventory_id)
            return {
                "inventory": inventory_response(inventory),
                "fields": [field_response(field) for field in tx.fields.list(inventory_id)],
            }

    @router.get("/inventory-groups")
    def list_groups() -> list[dict]:
        with store.transaction() as tx:
            return [group_response(group) for group in tx.groups.list()]

    return router
