"""Inventory template routes."""

from fastapi import Request, Response

from inventory_domain.templates import (
    create_template, delete_template, instantiate_template, list_templates, parse_template_create,
    parse_template_instantiate, parse_template_revision, parse_template_update, require_template, update_template,
)

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .responses import configuration_response, template_response
from .transactions import in_transaction


def template_routes(store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/inventory-templates")
    def list_all() -> list[dict]:
        with store.transaction() as tx:
            return [template_response(template) for template in list_templates(tx)]

    @router.post("/inventory-templates", status_code=201)
    async def create(request: Request) -> dict:
        data = parse_template_create(await read_json(request))
        return await in_transaction(store, lambda tx: template_response(create_template(tx, data)))

    @router.get("/inventory-templates/{template_id}")
    def get_template(template_id: str) -> dict:
        with store.transaction() as tx:
            return template_response(require_template(tx, template_id))

    @router.patch("/inventory-templates/{template_id}")
    async def update(template_id: str, request: Request) -> dict:
        data = parse_template_update(await read_json(request))
        return await in_transaction(store, lambda tx: template_response(update_template(tx, template_id, data)))

    @router.delete("/inventory-templates/{template_id}", status_code=204)
    async def delete(template_id: str, request: Request) -> Response:
        revision = parse_template_revision(await read_json(request))
        await in_transaction(store, lambda tx: delete_template(tx, template_id, revision))
        return Response(status_code=204)

    @router.post("/inventory-templates/{template_id}/inventories", status_code=201)
    async def instantiate(template_id: str, request: Request) -> dict:
        data = parse_template_instantiate(await read_json(request))
        return await in_transaction(
            store, lambda tx: configuration_response(*instantiate_template(tx, template_id, data))
        )

    return router
