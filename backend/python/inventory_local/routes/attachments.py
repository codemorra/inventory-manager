"""Upload, metadata, download, preview and discard of managed originals."""

import re
from collections.abc import Iterator
from typing import BinaryIO
from urllib.parse import unquote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from inventory_domain.attachments import (
    discard_attachment, get_attachment, parse_attachment_metadata, valid_filename,
)
from inventory_domain.errors import DomainError, InputError, Issue

from ..attachments import ManagedOriginals
from ..contract import ApiRouter, content_disposition
from ..sqlite import SqliteStore
from .responses import attachment_response


ROUTE = "/inventories/{inventory_id}/fields/{field_id}/attachments"


def file_response(request: Request, source: BinaryIO, headers: dict[str, str], media_type: str) -> Response:
    """Stream an opened original; the file is closed when the body ends or the client leaves."""
    if request.method == "HEAD":
        source.close()
        return Response(headers=headers, media_type=media_type)

    def chunks() -> Iterator[bytes]:
        with source:
            yield from iter(lambda: source.read(64 * 1024), b"")

    return StreamingResponse(chunks(), headers=headers, media_type=media_type)


def attachment_routes(originals: ManagedOriginals, store: SqliteStore) -> ApiRouter:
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
        filename, media_type = parse_attachment_metadata(
            filename, request.headers.get("x-file-type", "application/octet-stream")
        )
        staged = await originals.upload(inventory_id, field_id, filename, media_type, request.stream())
        return attachment_response(staged)

    @router.get(ROUTE + "/{file_id}")
    def read_attachment(inventory_id: str, field_id: str, file_id: str) -> dict:
        with store.transaction() as tx:
            return attachment_response(get_attachment(tx, inventory_id, field_id, file_id))

    @router.get(ROUTE + "/{file_id}/download")
    def download(inventory_id: str, field_id: str, file_id: str, request: Request) -> Response:
        metadata, source = originals.open(inventory_id, field_id, file_id)
        if not valid_filename(metadata.filename):
            source.close()
            raise DomainError("inventory_attachment_not_found", "Attachment content not found.")
        headers = {
            "content-disposition": content_disposition("attachment", metadata.filename),
            "content-length": str(metadata.byte_size),
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
        }
        return file_response(request, source, headers, "application/octet-stream")

    # Only signature-checked raster originals may be displayed as images.
    @router.get(ROUTE + "/{file_id}/preview")
    def preview(inventory_id: str, field_id: str, file_id: str, request: Request) -> Response:
        metadata, media_type, source = originals.preview(inventory_id, field_id, file_id)
        headers = {
            "content-length": str(metadata.byte_size),
            "content-disposition": 'inline; filename="preview"',
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
            "content-security-policy": "default-src 'none'; sandbox",
        }
        return file_response(request, source, headers, media_type)

    @router.delete(ROUTE + "/{file_id}", status_code=204)
    def discard(inventory_id: str, field_id: str, file_id: str) -> Response:
        with store.transaction(write=True) as tx:
            discard_attachment(tx, inventory_id, field_id, file_id)
        return Response(status_code=204)

    return router
