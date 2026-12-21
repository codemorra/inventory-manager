"""File transfer routes of the device API: resumable uploads and ranged downloads of originals.

Protocol (all routes need the device bearer; the account comes only from it):

- ``POST /api/v1/uploads`` ``{"sha256", "byte_size"}``: ``200 {"status": "present", "file"}`` when the
  account already holds the content (it is then held for the device), else ``201 {"status": "created",
  "upload": {"id", "offset", "byte_size", "expires_at"}}``.
- ``PATCH /api/v1/uploads/{id}`` with ``Upload-Offset`` and ``Content-Type: application/offset+octet-stream``
  appends at the confirmed offset; ``204`` with the new ``Upload-Offset``. Bytes received before a
  dropped connection are confirmed too.
- ``HEAD /api/v1/uploads/{id}``: ``Upload-Offset`` and ``Upload-Length``.
- ``POST /api/v1/uploads/{id}/complete``: verifies and publishes; ``200 {"file"}``.
- ``DELETE /api/v1/uploads/{id}``: abandons the upload; ``204``.
- ``GET``/``HEAD /api/v1/files/{sha256}``: the account's original, with a single byte range if asked.

Uploads and downloads take a transfer slot (server-wide and per device); without one the answer is
``503 busy`` with ``Retry-After``.
"""

import os
import re
import threading
from collections import Counter

import anyio
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from .devices import Device
from .files import READ_BUFFER, FileError, FileStore, StoredFile, Upload
from .http import ApiError, error_response

TRANSFERS_PER_DEVICE = 4
RETRY_AFTER_SECONDS = 5
UPLOAD_CONTENT_TYPE = "application/offset+octet-stream"
# Upload requests stream their body; ``http.ApiHeaders`` exempts them from the body limit.
UPLOAD_PATH = re.compile(r"/api/v1/uploads/[^/]+\Z")
RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)\Z")
STATUS = {
    "invalid_file": 422, "hash_mismatch": 422, "too_many_uploads": 429, "insufficient_storage": 507,
    "upload_not_found": 404, "file_not_found": 404, "offset_mismatch": 409, "upload_incomplete": 409,
    "upload_busy": 409, "upload_too_large": 413, "file_damaged": 500,
}


class TransferSlots:
    """Running uploads and downloads, limited server-wide and per device."""

    def __init__(self, limit: int, per_device: int = TRANSFERS_PER_DEVICE):
        self.limit = limit
        self.per_device = per_device
        self._devices: Counter[str] = Counter()
        self._lock = threading.Lock()

    def acquire(self, device_id: str) -> None:
        """Take a slot for ``device_id``.

        Raises:
            ApiError: ``503 busy`` when the server or the device has no free slot.
        """
        with self._lock:
            if self._devices.total() >= self.limit or self._devices[device_id] >= self.per_device:
                raise ApiError(503, "busy", "Too many transfers are running; retry later.", {"Retry-After": str(RETRY_AFTER_SECONDS)})
            self._devices[device_id] += 1

    def release(self, device_id: str) -> None:
        with self._lock:
            self._devices[device_id] -= 1
            if self._devices[device_id] <= 0:
                del self._devices[device_id]


class Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sha256: str
    byte_size: int


def _file_view(stored: StoredFile) -> dict:
    return {"sha256": stored.sha256, "byte_size": stored.byte_size}


def _upload_view(upload: Upload) -> dict:
    return {"id": upload.id, "offset": upload.received, "byte_size": upload.byte_size, "expires_at": upload.expires_at}


def parse_range(value: str | None, size: int) -> tuple[int, int] | None:
    """The inclusive byte range a ``Range`` header asks for, or ``None`` to send the whole file.

    A malformed header or several ranges are ignored (RFC 9110 allows it).

    Raises:
        ApiError: ``416`` when the range lies outside the file.
    """
    match = RANGE.match(value.strip()) if value else None
    if match is None or match[1] == match[2] == "":
        return None
    if match[1] and match[2] and int(match[2]) < int(match[1]):
        return None
    if match[1]:
        start, end = int(match[1]), int(match[2]) if match[2] else size - 1
    else:
        # A suffix of zero bytes selects nothing.
        start, end = (max(0, size - int(match[2])) if int(match[2]) else size), size - 1
    if start >= size:
        raise ApiError(416, "range_not_satisfiable", "The requested range lies outside the file.", {"Content-Range": f"bytes */{size}"})
    return start, min(end, size - 1)


class OpenFileResponse(Response):
    """Stream an already opened file; close it and free the transfer slot however the response ends."""

    def __init__(self, fd: int, start: int, length: int, status_code: int, headers: dict[str, str], release):
        super().__init__(status_code=status_code, headers=headers)
        self.fd = fd
        self.start = start
        self.length = length
        self.release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with anyio.create_task_group() as group:

                async def disconnected() -> None:
                    while (await receive())["type"] != "http.disconnect":
                        pass
                    group.cancel_scope.cancel()

                group.start_soon(disconnected)
                await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
                position, end = self.start, self.start + self.length
                while position < end:
                    chunk = await anyio.to_thread.run_sync(os.pread, self.fd, min(READ_BUFFER, end - position), position)
                    if not chunk:
                        raise OSError("The stored file ended early.")
                    position += len(chunk)
                    await send({"type": "http.response.body", "body": chunk, "more_body": position < end})
                if self.length == 0:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                group.cancel_scope.cancel()
        finally:
            os.close(self.fd)
            self.release()


def add_file_routes(router: APIRouter, files: FileStore | None, slots: TransferSlots, current_device) -> None:
    """Add the transfer routes to the device ``router``.

    Args:
        current_device: The dependency that authenticates the device bearer.
    """

    def store() -> FileStore:
        if files is None:
            raise ApiError(503, "unavailable", "File transfers are not available.")
        return files

    @router.post("/uploads")
    def create_upload(body: Declaration, device: Device = Depends(current_device)) -> JSONResponse:
        result = store().create(device, body.sha256, body.byte_size)
        if isinstance(result, StoredFile):
            return JSONResponse({"status": "present", "file": _file_view(result)})
        return JSONResponse({"status": "created", "upload": _upload_view(result)}, status_code=201)

    @router.head("/uploads/{upload_id}")
    def upload_state(upload_id: str, device: Device = Depends(current_device)) -> Response:
        upload = store().upload(device, upload_id)
        return Response(status_code=200, headers={"Upload-Offset": str(upload.received), "Upload-Length": str(upload.byte_size)})

    @router.patch("/uploads/{upload_id}")
    async def append(upload_id: str, request: Request, device: Device = Depends(current_device)) -> Response:
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != UPLOAD_CONTENT_TYPE:
            raise ApiError(415, "unsupported_media_type", f"The body must be {UPLOAD_CONTENT_TYPE}.")
        offset = request.headers.get("upload-offset", "")
        declared = request.headers.get("content-length")
        if not offset.isdigit() or (declared is not None and not declared.isdigit()):
            raise ApiError(422, "invalid_request", "The request is not valid.")
        slots.acquire(device.id)
        try:
            writer = await run_in_threadpool(store().append, device, upload_id, int(offset))
            refusal: FileError | None = None
            try:
                if declared is not None and int(declared) > writer.remaining:
                    writer.discard = True
                    raise FileError("upload_too_large", "The upload is longer than its declared size.", writer.upload.received)
                async for chunk in request.stream():
                    await run_in_threadpool(writer.write, chunk)
            except ClientDisconnect:
                pass
            except FileError as error:
                refusal = error
            finally:
                confirmed = await run_in_threadpool(writer.finish)
        finally:
            slots.release(device.id)
        if refusal is not None:
            raise FileError(refusal.code, str(refusal), confirmed)
        return Response(status_code=204, headers={"Upload-Offset": str(confirmed)})

    @router.post("/uploads/{upload_id}/complete")
    def complete(upload_id: str, device: Device = Depends(current_device)) -> dict:
        return {"file": _file_view(store().complete(device, upload_id))}

    @router.delete("/uploads/{upload_id}", status_code=204)
    def abandon(upload_id: str, device: Device = Depends(current_device)) -> Response:
        store().abandon(device, upload_id)
        return Response(status_code=204)

    def headers(stored: StoredFile) -> dict[str, str]:
        return {
            "Accept-Ranges": "bytes", "ETag": f'"{stored.sha256}"', "Content-Type": "application/octet-stream",
            "Content-Length": str(stored.byte_size),
        }

    @router.head("/files/{sha256}")
    def file_state(sha256: str, device: Device = Depends(current_device)) -> Response:
        fd, stored = store().open(device.account_id, sha256)
        os.close(fd)
        return Response(status_code=200, headers=headers(stored))

    @router.get("/files/{sha256}")
    def download(sha256: str, request: Request, device: Device = Depends(current_device)) -> Response:
        slots.acquire(device.id)
        try:
            fd, stored = store().open(device.account_id, sha256)
        except BaseException:
            slots.release(device.id)
            raise
        try:
            selected = parse_range(request.headers.get("range"), stored.byte_size)
        except BaseException:
            os.close(fd)
            slots.release(device.id)
            raise
        response_headers = headers(stored)
        if selected is None:
            return OpenFileResponse(fd, 0, stored.byte_size, 200, response_headers, lambda: slots.release(device.id))
        start, end = selected
        response_headers.update({"Content-Length": str(end - start + 1), "Content-Range": f"bytes {start}-{end}/{stored.byte_size}"})
        return OpenFileResponse(fd, start, end - start + 1, 206, response_headers, lambda: slots.release(device.id))


def install_file_errors(app: FastAPI) -> None:
    """Render refused file operations with their status; an offset where the client continues goes in ``Upload-Offset``."""

    @app.exception_handler(FileError)
    def file_error(_request: Request, error: FileError) -> JSONResponse:
        headers = {"Upload-Offset": str(error.offset)} if error.offset is not None else None
        return error_response(STATUS[error.code], error.code, str(error), headers)
