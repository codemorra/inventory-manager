"""Field and option routes."""

from fastapi import Request, Response

from inventory_domain.deletion import delete_field
from inventory_domain.fields import create_field, parse_field_create, parse_field_update, require_field, update_field
from inventory_domain.inventories import list_fields
from inventory_domain.options import (
    create_option, delete_option, list_options, parse_option, parse_option_update, rename_option,
)

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .transactions import in_transaction
from .responses import field_response, option_response


FIELDS = "/inventories/{inventory_id}/fields"
OPTIONS = FIELDS + "/{field_id}/options"


def field_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get(FIELDS)
    def read_fields(inventory_id: str) -> list[dict]:
        with store.transaction() as tx:
            return [field_response(field) for field in list_fields(tx, inventory_id)]

    @router.post(FIELDS, status_code=201)
    async def create(inventory_id: str, request: Request) -> dict:
        data = parse_field_create(await read_json(request))
        return await in_transaction(store, lambda tx: field_response(create_field(tx, inventory_id, data)))

    @router.get(FIELDS + "/{field_id}")
    def read_field(inventory_id: str, field_id: str) -> dict:
        with store.transaction() as tx:
            return field_response(require_field(tx, inventory_id, field_id))

    @router.patch(FIELDS + "/{field_id}")
    async def update(inventory_id: str, field_id: str, request: Request) -> dict:
        data = parse_field_update(await read_json(request))
        return await in_transaction(
            store, lambda tx: field_response(update_field(tx, inventory_id, field_id, data))
        )

    @router.delete(FIELDS + "/{field_id}", status_code=204)
    async def remove(inventory_id: str, field_id: str, request: Request) -> Response:
        # The body is unused, but malformed JSON is rejected as by ``express.json``.
        await read_json(request)
        await in_transaction(store, lambda tx: delete_field(tx, inventory_id, field_id))
        return Response(status_code=204)

    @router.get(OPTIONS)
    def read_options(inventory_id: str, field_id: str) -> list[dict]:
        with store.transaction() as tx:
            return [option_response(option) for option in list_options(tx, inventory_id, field_id)]

    @router.post(OPTIONS, status_code=201)
    async def add_option(inventory_id: str, field_id: str, request: Request) -> dict:
        data = parse_option(await read_json(request))
        return await in_transaction(
            store, lambda tx: option_response(create_option(tx, inventory_id, field_id, data))
        )

    @router.patch(OPTIONS + "/{option_id}")
    async def change_option(inventory_id: str, field_id: str, option_id: str, request: Request) -> dict:
        data = parse_option_update(await read_json(request))
        return await in_transaction(
            store, lambda tx: option_response(rename_option(tx, inventory_id, field_id, option_id, data))
        )

    @router.delete(OPTIONS + "/{option_id}", status_code=204)
    async def remove_option(inventory_id: str, field_id: str, option_id: str, request: Request) -> Response:
        await read_json(request)
        await in_transaction(store, lambda tx: delete_option(tx, inventory_id, field_id, option_id))
        return Response(status_code=204)

    return router
