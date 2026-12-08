"""Inventory exports and archive imports."""

import asyncio
from collections.abc import Iterator

from fastapi import Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

from inventory_domain.validation import UNDEFINED, enum_value, strict_object

from ..contract import ApiResponse, ApiRouter, content_disposition, error_response, read_json
from ..exchange import BLOCK
from ..exports import Exports
from ..imports import Imports
from .responses import inventory_response

EXPORTS = "/inventories/{inventory_id}/exports"
ARCHIVE_TYPES = {"application/zip", "application/octet-stream"}
EXPORT_FORMATS = ("zip", "csv", "markdown")


def has_body(request: Request) -> bool:
    """Match ``type-is``: a declared length, even zero, or a transfer encoding."""
    length = request.headers.get("content-length")
    return "transfer-encoding" in request.headers or (length is not None and length.strip().isdigit())


def exchange_routes(exports: Exports, imports: Imports) -> ApiRouter:
    router = ApiRouter()

    @router.post(EXPORTS, status_code=201)
    async def prepare_export(inventory_id: str, request: Request) -> dict:
        body = await read_json(request)
        data = strict_object(
            {} if body is UNDEFINED else body,
            {"format": lambda value, at: enum_value(value, EXPORT_FORMATS, at)}, optional=("format",),
        )
        prepared = await asyncio.to_thread(exports.prepare, inventory_id, data.get("format", "zip"))
        if await request.is_disconnected():
            # Nobody can learn the identity of this export.
            exports.dispose(exports.take(inventory_id, prepared["id"]))
        return prepared

    # A header probe must not consume the single-use artifact.
    @router.head(EXPORTS + "/{export_id}/download")
    def probe_download() -> Response:
        return PlainTextResponse("Method Not Allowed", status_code=405)

    @router.get(EXPORTS + "/{export_id}/download")
    def download_export(inventory_id: str, export_id: str) -> Response:
        artifact = exports.take(inventory_id, export_id)
        try:
            source = artifact.path.open("rb")
        except BaseException:
            exports.dispose(artifact)
            raise

        def chunks() -> Iterator[bytes]:
            try:
                with source:
                    yield from iter(lambda: source.read(BLOCK), b"")
            finally:
                exports.dispose(artifact)

        return StreamingResponse(chunks(), media_type=artifact.media_type, headers={
            "content-disposition": content_disposition("attachment", artifact.filename),
            "content-length": str(artifact.byte_size),
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
        })

    @router.delete(EXPORTS + "/{export_id}", status_code=204)
    def discard_export(inventory_id: str, export_id: str) -> Response:
        exports.dispose(exports.take(inventory_id, export_id))
        return Response(status_code=204)

    @router.post("/inventory-imports")
    async def prepare_import(request: Request) -> Response:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not has_body(request) or media_type not in ARCHIVE_TYPES:
            return error_response(415, "An application/zip or application/octet-stream archive body is required.")
        return ApiResponse(await imports.prepare(request.stream()), status_code=201)

    @router.get("/inventory-imports/{import_id}")
    def read_import(import_id: str) -> dict:
        return imports.read(import_id)

    @router.post("/inventory-imports/{import_id}/confirm")
    async def confirm_import(import_id: str, request: Request) -> dict:
        return inventory_response(await imports.confirm(import_id, await read_json(request)))

    @router.delete("/inventory-imports/{import_id}", status_code=204)
    def discard_import(import_id: str) -> Response:
        imports.discard(import_id)
        return Response(status_code=204)

    return router
