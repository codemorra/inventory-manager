"""Inventory group routes."""

from fastapi import Request, Response

from inventory_domain.groups import create_group, delete_group, parse_group, rename_group

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .transactions import in_transaction
from .responses import group_response


def group_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventory-groups")
    def list_groups() -> list[dict]:
        with store.transaction() as tx:
            return [group_response(group) for group in tx.groups.list()]

    @router.post("/inventory-groups", status_code=201)
    async def create(request: Request) -> dict:
        data = parse_group(await read_json(request))
        return await in_transaction(store, lambda tx: group_response(create_group(tx, data)))

    @router.patch("/inventory-groups/{group_id}")
    async def rename(group_id: str, request: Request) -> dict:
        data = parse_group(await read_json(request))
        return await in_transaction(store, lambda tx: group_response(rename_group(tx, group_id, data)))

    @router.delete("/inventory-groups/{group_id}", status_code=204)
    def delete(group_id: str) -> Response:
        with store.transaction(write=True) as tx:
            delete_group(tx, group_id)
        return Response(status_code=204)

    return router
