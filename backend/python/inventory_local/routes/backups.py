"""Backups and backup restores, ported from ``routes/backups.ts`` and ``routes/restores.ts``."""

import asyncio
from collections.abc import Iterator

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from inventory_domain.backups import UUID
from inventory_domain.errors import InputError, Issue
from inventory_domain.validation import string_value, strict_object

from ..automatic import AutomaticBackups
from ..backups import BLOCK, BackupCatalog
from ..contract import ApiResponse, ApiRouter, content_disposition, error_response, read_json
from ..restores import Restores
from ..runtime import StorageOperations
from .exchange import ARCHIVE_TYPES, has_body


def restore_id(value: str) -> str:
    """Validate a path identity like ``z.uuid().parse``."""
    if not UUID.fullmatch(value):
        raise InputError([Issue((), "invalid_format", "Invalid UUID")])
    return value


def backup_routes(
    catalog: BackupCatalog, restores: Restores, operations: StorageOperations, automatic: AutomaticBackups,
) -> ApiRouter:
    router = ApiRouter()

    # ``Cache-Control: no-store`` for these paths is added by the app middleware, also on errors.
    @router.get("/backups/schedule")
    async def schedule() -> dict:
        return await asyncio.to_thread(automatic.read)

    @router.put("/backups/schedule")
    async def update_schedule(request: Request) -> dict:
        body = await read_json(request)
        result = await asyncio.to_thread(automatic.update, body)
        # The check waits until this request has completed before it may pause the runtime.
        automatic.tick()
        return result

    @router.post("/backups", status_code=201)
    async def create(request: Request) -> dict:
        # The body is unused, but malformed JSON is rejected as by ``express.json``.
        await read_json(request)
        return await operations.backup(request.scope)

    @router.get("/backups")
    def list_backups() -> list[dict]:
        return catalog.list()

    @router.delete("/backups/{filename}", status_code=204)
    async def delete(filename: str, request: Request) -> Response:
        await read_json(request)
        await asyncio.to_thread(catalog.remove, filename)
        return Response(status_code=204)

    @router.get("/backups/{filename}/download")
    def download(filename: str, request: Request) -> Response:
        backup = catalog.download(filename)
        headers = {
            "content-disposition": content_disposition("attachment", backup.filename),
            "content-length": str(backup.byte_size),
            "x-content-type-options": "nosniff",
        }
        if request.method == "HEAD":
            backup.file.close()
            backup.release()
            return Response(headers=headers, media_type="application/zip")

        def chunks() -> Iterator[bytes]:
            try:
                with backup.file:
                    yield from iter(lambda: backup.file.read(BLOCK), b"")
            finally:
                backup.release()

        return StreamingResponse(chunks(), headers=headers, media_type="application/zip")

    @router.post("/backup-restores")
    async def prepare(request: Request) -> Response:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        body = await read_json(request)
        if has_body(request) and media_type == "application/json":
            filename = strict_object(body, {"filename": string_value})["filename"]
            prepared = await asyncio.to_thread(restores.prepare_stored, filename)
        elif has_body(request) and media_type in ARCHIVE_TYPES:
            prepared = await restores.prepare(request.stream())
        else:
            return error_response(415, "Select a stored backup or upload an application/zip archive.")
        if await request.is_disconnected():
            # Nobody can learn the identity of this preview.
            await asyncio.to_thread(restores.discard, prepared["id"])
        return ApiResponse(prepared, status_code=201)

    @router.get("/backup-restores/{identity}")
    def read_restore(identity: str) -> dict:
        return restores.read(restore_id(identity))

    @router.delete("/backup-restores/{identity}", status_code=204)
    async def discard_restore(identity: str, request: Request) -> Response:
        await read_json(request)
        await asyncio.to_thread(restores.discard, restore_id(identity))
        return Response(status_code=204)

    @router.post("/backup-restores/{identity}/confirm")
    async def confirm_restore(identity: str, request: Request) -> dict:
        await read_json(request)
        return await operations.restore(restore_id(identity), request.scope)

    return router
