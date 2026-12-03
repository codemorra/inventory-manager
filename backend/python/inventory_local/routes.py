"""Adapt the qualified inventory operations to the existing frontend calls."""

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from .attachments import (
    MEDIA_TYPE, add_stage, attachment, blob_path, discard_stage, open_blob,
    require_attachment_field, valid_filename,
)
from .batch import Batch, apply_batch
from .persistence import (
    INVENTORY_COLUMNS, InventoryStore, LocalError, fields, inventory, item_response, item_rows,
)


ATTACHMENT_ROUTE = "/inventories/{inventory_id}/fields/{field_id}/attachments"


def validation_issue(location: list, message: str, kind: str = "value_error") -> HTTPException:
    """Construct an API validation failure in the legacy envelope."""
    return HTTPException(422, [{"loc": ["body", *location], "type": kind, "msg": message}])


async def parse_batch(request: Request) -> Batch:
    """Read the bounded JSON table request and return the validated edit model."""
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "Request body too large.")
        payload.extend(chunk)
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError) as error:
        raise validation_issue([], "Invalid JSON.", "json_invalid") from error
    try:
        return Batch.model_validate(data)
    except ValidationError as error:
        issues = []
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            kind = issue["type"]
            if kind in {"missing", "int_type", "string_type", "list_type", "model_type"}:
                kind = "invalid_type"
            issues.append({"loc": ["body", *issue["loc"]], "type": kind, "msg": issue["msg"]})
        raise HTTPException(422, issues) from error


def local_routes(root: Path, store: InventoryStore) -> APIRouter:
    """Mount only the database and file operations required for the qualification."""
    router = APIRouter(prefix="/api")
    originals = root / "data" / "attachments"

    @router.get("/inventories")
    def list_inventories() -> list[dict]:
        with store.transaction() as db:
            return [dict(row) for row in db.exec_driver_sql(
                f"SELECT {INVENTORY_COLUMNS} FROM inventories WHERE deleted_at IS NULL ORDER BY name"
            ).mappings()]

    @router.get("/inventories/{inventory_id}")
    def get_inventory(inventory_id: str) -> dict:
        with store.transaction() as db:
            return dict(inventory(db, inventory_id))

    @router.get("/inventories/{inventory_id}/fields")
    def read_fields(inventory_id: str) -> list[dict]:
        with store.transaction() as db:
            inventory(db, inventory_id)
            return fields(db, inventory_id)

    @router.get("/inventories/{inventory_id}/configuration")
    def configuration(inventory_id: str) -> dict:
        with store.transaction() as db:
            return {"inventory": dict(inventory(db, inventory_id)), "fields": fields(db, inventory_id)}

    @router.get("/inventories/{inventory_id}/items")
    def list_items(inventory_id: str) -> list[dict]:
        with store.transaction() as db:
            inventory(db, inventory_id)
            return [item_response(db, row) for row in item_rows(db, inventory_id)]

    @router.patch("/inventories/{inventory_id}/items")
    async def save_items(inventory_id: str, request: Request) -> list[dict]:
        draft = await parse_batch(request)

        def save() -> list[dict]:
            with store.transaction(write=True) as db:
                return apply_batch(db, inventory_id, draft)

        return await asyncio.to_thread(save)

    @router.get("/inventory-groups")
    def list_groups() -> list[dict]:
        with store.transaction() as db:
            return [dict(row) for row in db.exec_driver_sql(
                """SELECT id, name, created_at, updated_at FROM inventory_groups
                WHERE deleted_at IS NULL ORDER BY name"""
            ).mappings()]

    @router.get("/application-settings")
    def settings(response: Response) -> dict:
        path = root / "config" / "settings.json"
        document = json.loads(path.read_bytes()) if path.exists() else {}
        response.headers["Cache-Control"] = "no-store"
        return {
            "version": 1,
            "revision": document.get("revision", 0),
            "preferences": {
                "language": "system", "theme": "system", "accent": "turquoise",
                "attachmentWarnings": "show", **document.get("preferences", {}),
            },
        }

    @router.get("/inventory-view-preferences")
    def list_views(response: Response) -> list[dict]:
        response.headers["Cache-Control"] = "no-store"
        with store.transaction() as db:
            return [
                {**row, "preferences": json.loads(row["preferences"])}
                for row in db.exec_driver_sql(
                    """SELECT v.inventory_id, v.revision, v.preferences FROM inventory_views v
                    JOIN inventories i ON i.id = v.inventory_id WHERE i.deleted_at IS NULL"""
                ).mappings()
            ]

    @router.post(ATTACHMENT_ROUTE, status_code=201)
    async def upload(inventory_id: str, field_id: str, request: Request) -> dict:
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/octet-stream":
            raise validation_issue([], "Upload must use application/octet-stream.")
        filename_header = request.headers.get("x-file-name", "")
        try:
            if re.search(r"%(?![0-9a-fA-F]{2})", filename_header):
                raise ValueError("Invalid escape")
            filename = unquote(filename_header, errors="strict")
        except ValueError as error:
            raise validation_issue(["filename"], "Filename must be URI-encoded UTF-8.") from error
        if not valid_filename(filename):
            raise validation_issue(["filename"], "Invalid filename.")
        media_type = request.headers.get("x-file-type", "application/octet-stream")
        if not re.fullmatch(MEDIA_TYPE, media_type):
            raise validation_issue(["media_type"], "Invalid media type.", "invalid_format")
        with store.transaction() as db:
            require_attachment_field(db, inventory_id, field_id)
        originals.mkdir(exist_ok=True, mode=0o700)
        file_id = str(uuid4())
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
            with store.transaction(write=True) as db:
                result = add_stage(db, inventory_id, field_id, file_id, filename, media_type, size, digest.hexdigest())
        except BaseException:
            staging.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            raise
        return result

    @router.get(ATTACHMENT_ROUTE + "/{file_id}")
    def read_attachment(inventory_id: str, field_id: str, file_id: str) -> dict:
        with store.transaction() as db:
            return dict(attachment(db, inventory_id, field_id, file_id))

    @router.api_route(ATTACHMENT_ROUTE + "/{file_id}/download", methods=["GET", "HEAD"])
    def download(inventory_id: str, field_id: str, file_id: str, request: Request) -> Response:
        with store.transaction() as db:
            metadata = attachment(db, inventory_id, field_id, file_id)
            if not valid_filename(metadata["filename"]):
                raise LocalError(404, "inventory_attachment_not_found", "Attachment content not found.")
            try:
                source = open_blob(originals, file_id, metadata["byte_size"])
            except (OSError, ValueError) as error:
                raise LocalError(404, "inventory_attachment_not_found", "Attachment content not found.") from error
        name = metadata["filename"]
        fallback = name.encode("latin-1", errors="replace").decode("latin-1")
        fallback = fallback.replace('\\', '\\\\').replace('"', '\\"')
        disposition = f'attachment; filename="{fallback}"'
        if not name.isascii():
            disposition += f"; filename*=UTF-8''{quote(name, safe='')}"
        headers = {
            "content-disposition": disposition,
            "content-length": str(metadata["byte_size"]),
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

    @router.delete(ATTACHMENT_ROUTE + "/{file_id}", status_code=204)
    def discard(inventory_id: str, field_id: str, file_id: str) -> Response:
        with store.transaction(write=True) as db:
            discard_stage(db, inventory_id, field_id, file_id)
        return Response(status_code=204)

    return router
