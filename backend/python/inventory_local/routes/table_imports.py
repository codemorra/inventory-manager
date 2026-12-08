"""Previews and publication of foreign CSV and Markdown tables."""

from fastapi import Request
from fastapi.responses import Response

from inventory_domain.validation import integer_value, js_number, strict_object

from ..contract import ApiResponse, ApiRouter, error_response, read_json
from ..table_imports import TableImports
from .exchange import has_body
from .responses import inventory_response

ROUTE = "/inventory-table-imports"
TABLE_TYPES = {"text/csv", "text/markdown", "text/plain", "application/octet-stream"}


def query_object(request: Request) -> dict[str, str | list[str]]:
    """Group query parameters like Node's ``querystring``: repeated names become arrays."""
    query: dict[str, str | list[str]] = {}
    for key, value in request.query_params.multi_items():
        previous = query.get(key)
        query[key] = value if previous is None else [*([previous] if isinstance(previous, str) else previous), value]
    return query


def _page(minimum: int, maximum: int | None):
    return lambda value, at: integer_value(js_number(value), minimum, maximum, at, coerce=False)


def table_import_routes(tables: TableImports) -> ApiRouter:
    router = ApiRouter()

    @router.post(ROUTE)
    async def prepare(request: Request) -> Response:
        # ``express.json`` reads JSON bodies before routing, rejecting malformed ones.
        await read_json(request)
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not has_body(request) or media_type not in TABLE_TYPES:
            return error_response(
                415, "A text/csv, text/markdown, text/plain or application/octet-stream file body is required."
            )
        return ApiResponse(await tables.prepare(request.stream(), query_object(request)), status_code=201)

    @router.get(ROUTE + "/{import_id}")
    def read(import_id: str) -> dict:
        return tables.read(import_id)

    @router.get(ROUTE + "/{import_id}/rows")
    def rows(import_id: str, request: Request) -> dict:
        page = strict_object(
            query_object(request), {"offset": _page(0, None), "limit": _page(1, 200)}, optional=("offset", "limit"),
        )
        return tables.rows(import_id, page.get("offset", 0), page.get("limit", 50))

    @router.post(ROUTE + "/{import_id}/validate")
    async def validate(import_id: str, request: Request) -> dict:
        body = await read_json(request)
        return tables.validate(import_id, body)

    @router.post(ROUTE + "/{import_id}/confirm")
    async def confirm(import_id: str, request: Request) -> dict:
        return inventory_response(await tables.confirm(import_id, await read_json(request)))

    @router.delete(ROUTE + "/{import_id}", status_code=204)
    def discard(import_id: str) -> Response:
        tables.discard(import_id)
        return Response(status_code=204)

    return router
