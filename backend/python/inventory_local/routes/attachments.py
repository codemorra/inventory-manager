"""Upload, metadata, download and discard of managed originals."""

import asyncio
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from inventory_domain.attachments import (
    discard_attachment, get_attachment, require_attachment_field, stage_attachment,
    valid_filename, valid_media_type,
)
from inventory_domain.errors import DomainError, InputError, Issue
from inventory_domain.identity import new_id

from ..attachments import blob_path, open_blob
from ..contract import ApiRouter
from ..sqlite import SqliteStore
from .responses import attachment_response


ROUTE = "/inventories/{inventory_id}/fields/{field_id}/attachments"


def attachment_routes(originals: Path, store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.post(ROUTE, status_code=201)
    async def upload(inventory_id: str, field_id: str, request: Request) -> dict:
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/octet-stream":
            raise InputError([Issue((), "value_error", "Upload must use application/octet-stream.")])
        filename_header = request.headers.get("x-file-name", "")
        try:
            if re.search(r"%(?![0-9a-fA-F]{2})", filename_header):
                raise ValueError("Invalid escape")
            filename = unquote(filename_header, errors="strict")
        except ValueError as error:
            raise InputError([Issue(("filename",), "value_error", "Filename must be URI-encoded UTF-8.")]) from error
        if not valid_filename(filename):
            raise InputError([Issue(("filename",), "value_error", "Invalid filename.")])
        media_type = request.headers.get("x-file-type", "application/octet-stream")
        if not valid_media_type(media_type):
            raise InputError([Issue(("media_type",), "invalid_format", "Invalid media type.")])
        with store.transaction() as tx:
            require_attachment_field(tx, inventory_id, field_id)
        originals.mkdir(exist_ok=True, mode=0o700)
        file_id = new_id()
        destination = blob_path(originals, file_id)
        staging = destination.with_suffix(".upload")
        digest, size = hashlib.sha256(), 0
        try:
            fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as file:
                async for chunk in request.stream():
                    # Keep file I/O and hashing outside the write transaction.
                    await asyncio.to_thread(file.write, chunk)
                    size += len(chunk)
                    digest.update(chunk)
                await asyncio.to_thread(file.flush)
                await asyncio.to_thread(os.fsync, file.fileno())
            staging.rename(destination)
            with store.transaction(write=True) as tx:
                staged = stage_attachment(
                    tx, inventory_id, field_id, file_id, filename, media_type, size, digest.hexdigest()
                )
        except BaseException:
            staging.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            raise
        return attachment_response(staged)

    @router.get(ROUTE + "/{file_id}")
    def read_attachment(inventory_id: str, field_id: str, file_id: str) -> dict:
        with store.transaction() as tx:
            return attachment_response(get_attachment(tx, inventory_id, field_id, file_id))

    @router.api_route(ROUTE + "/{file_id}/download", methods=["GET", "HEAD"])
    def download(inventory_id: str, field_id: str, file_id: str, request: Request) -> Response:
        missing = DomainError("inventory_attachment_not_found", "Attachment content not found.")
        with store.transaction() as tx:
            metadata = get_attachment(tx, inventory_id, field_id, file_id)
            if not valid_filename(metadata.filename):
                raise missing
            try:
                source = open_blob(originals, file_id, metadata.byte_size)
            except (OSError, ValueError) as error:
                raise missing from error
        name = metadata.filename
        fallback = name.encode("latin-1", errors="replace").decode("latin-1")
        fallback = fallback.replace('\\', '\\\\').replace('"', '\\"')
        disposition = f'attachment; filename="{fallback}"'
        if not name.isascii():
            disposition += f"; filename*=UTF-8''{quote(name, safe='')}"
        headers = {
            "content-disposition": disposition,
            "content-length": str(metadata.byte_size),
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
        }
        if request.method == "HEAD":
            source.close()
            return Response(headers=headers, media_type="application/octet-stream")

        def chunks():
            with source:
                yield from iter(lambda: source.read(64 * 1024), b"")

        return StreamingResponse(chunks(), headers=headers, media_type="application/octet-stream")

    @router.delete(ROUTE + "/{file_id}", status_code=204)
    def discard(inventory_id: str, field_id: str, file_id: str) -> Response:
        with store.transaction(write=True) as tx:
            discard_attachment(tx, inventory_id, field_id, file_id)
        return Response(status_code=204)

    return router
