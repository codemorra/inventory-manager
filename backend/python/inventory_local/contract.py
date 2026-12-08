"""HTTP conventions of the 1.1.0 Express API.

Covers JSON rendering, ``express.json`` body parsing and the error envelopes
of ``backend/src/routes/error-handler.ts``: domain errors as
``{"detail": {"code", "message", "item_id"?}}``, validation failures as a
``loc``/``type``/``msg`` list, plain strings for transport failures.
"""

import logging
import re
from urllib.parse import quote

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from inventory_domain import json_values
from inventory_domain.errors import DomainError, InputError, Issue
from inventory_domain.validation import UNDEFINED


BODY_LIMIT = 1024 * 1024
JSON_TYPE = re.compile(r"application/json\s*(?:;.*)?", re.IGNORECASE)
# ``express.json`` in strict mode only accepts an object or array at the top level.
STRICT_START = re.compile(r"[\x20\x09\x0a\x0d]*[{\[]")
# Status codes for domain codes; any other code is a 404, as in the TypeScript handler.
STATUS = {
    **dict.fromkeys(("application_settings_unavailable", "backup_schedule_unavailable"), 503),
    "attachment_preview_unavailable": 415,
    **dict.fromkeys((
        "application_data_changed", "backup_conflict", "storage_location_conflict",
        "application_settings_conflict", "inventory_view_conflict", "inventory_import_conflict",
        "inventory_export_conflict", "attachment_already_attached", "inventory_item_conflict",
        "inventory_template_conflict", "inventory_configuration_conflict",
    ), 409),
    **dict.fromkeys((
        "invalid_backup_archive", "storage_location_invalid", "invalid_inventory_archive",
        "invalid_inventory_table_values", "unsupported_inventory_archive_version",
        "inventory_export_unavailable", "inventory_field_options_not_supported",
        "automatic_id_exhausted", "invalid_inventory_field_configuration",
        "invalid_inventory_item_value", "table_too_large", "invalid_table_encoding", "empty_table",
        "invalid_csv", "invalid_markdown_table", "inconsistent_table_columns",
    ), 422),
}
logger = logging.getLogger(__name__)
# Grammar of the ``content-disposition`` 2.0 package used by ``res.attachment``.
TOKEN = re.compile(r"[!#$%&'*+.0-9A-Z^_`a-z|~-]+")
TEXT = re.compile(r"[\x20-\x7e\x80-\xff]*")
ASCII_TEXT = re.compile(r"[\x20-\x7e]*")
PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def content_disposition(kind: str, filename: str) -> str:
    """Format the header as Express does for ``res.attachment(filename)``.

    Plain ASCII names are sent as ``filename``, quoted only if they are not a
    token. Other names get an ASCII fallback, with ``?`` for every UTF-16 code
    unit outside printable ASCII, and an RFC 8187 ``filename*``.
    """
    if ASCII_TEXT.fullmatch(filename) and not PERCENT_ESCAPE.search(filename):
        parameters = {"filename": filename}
    else:
        fallback = "".join(char if " " <= char <= "~" else "?" * (2 if ord(char) > 0xFFFF else 1) for char in filename)
        # ``encodeURIComponent`` plus percent-encoding of ``'()*``.
        parameters = {"filename": fallback, "filename*": "UTF-8''" + quote(filename, safe="!")}
    header = kind
    for name, value in parameters.items():
        if TOKEN.fullmatch(value):
            header += f"; {name}={value}"
        elif TEXT.fullmatch(value):
            header += f'; {name}="' + re.sub(r'[\\"]', lambda match: "\\" + match[0], value) + '"'
        else:
            raise ValueError("Unsupported Content-Disposition value.")
    return header


class ApiResponse(JSONResponse):
    """Render JSON byte-compatible with ``JSON.stringify`` and Express' content type."""

    media_type = "application/json; charset=utf-8"

    def render(self, content: object) -> bytes:
        return json_values.dumps(content).encode()


def error_response(status: int, detail: object, headers: dict[str, str] | None = None) -> ApiResponse:
    """Wrap a failure in the ``detail`` envelope."""
    return ApiResponse({"detail": detail}, status_code=status, headers=headers)


def issues_response(issues: list[Issue] | tuple[Issue, ...]) -> ApiResponse:
    """Report validation issues with their location under ``body``."""
    return error_response(422, [
        {"type": issue.type, "loc": ["body", *issue.loc], "msg": issue.msg} for issue in issues
    ])


class ApiRouter(APIRouter):
    """Answer ``HEAD`` on every ``GET`` route like Express; Uvicorn omits the body."""

    def get(self, path: str, **options: Any) -> Callable:
        return self.api_route(path, methods=["GET", "HEAD"], **options)


class BodyError(Exception):
    """A request body that ``express.json`` would refuse before routing."""

    def __init__(self, response: ApiResponse):
        super().__init__(response.status_code)
        self.response = response


async def read_json(request: Request) -> object:
    """Read a request body like ``express.json({limit: "1mb"})``.

    Requests without a body or without a JSON content type yield ``UNDEFINED``;
    an empty JSON body is an empty object. Invalid UTF-8 is replaced, and a leading BOM is ignored.

    Raises:
        BodyError: 413 beyond the limit, 422 ``json_invalid`` for malformed JSON.
    """
    has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
    if not has_body or not JSON_TYPE.fullmatch(request.headers.get("content-type", "")):
        return UNDEFINED
    too_large = BodyError(error_response(413, "Request body too large."))
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > BODY_LIMIT:
        raise too_large
    payload = bytearray()
    async for chunk in request.stream():
        payload.extend(chunk)
        if len(payload) > BODY_LIMIT:
            raise too_large
    if not payload:
        return {}
    text = payload.decode("utf-8", errors="replace").removeprefix("﻿")
    try:
        if not STRICT_START.match(text):
            raise ValueError("Only objects and arrays are accepted.")
        return json_values.loads(text)
    except ValueError as error:
        raise BodyError(issues_response([Issue((), "json_invalid", "Invalid JSON.")])) from error


def install_error_handlers(app: FastAPI) -> None:
    """Map domain, input, body and routing failures to the legacy envelopes."""

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, error: DomainError) -> ApiResponse:
        detail = {"code": error.code, "message": error.message}
        if error.item_id is not None:
            detail["item_id"] = error.item_id
        return error_response(STATUS.get(error.code, 404), detail)

    @app.exception_handler(InputError)
    async def input_error(request: Request, error: InputError) -> ApiResponse:
        return issues_response(error.issues)

    @app.exception_handler(BodyError)
    async def body_error(request: Request, error: BodyError) -> ApiResponse:
        # Express rejects bodies before any router middleware runs.
        request.state.body_rejected = True
        return error.response

    @app.exception_handler(HTTPException)
    async def routing_error(request: Request, error: HTTPException) -> ApiResponse:
        # Express answers an unsupported method on a known path with the generic 404.
        if error.status_code in {404, 405}:
            return error_response(404, "Not Found")
        return error_response(error.status_code, error.detail, getattr(error, "headers", None))

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, error: Exception) -> ApiResponse:
        logger.error("Unexpected request error", exc_info=error)
        return error_response(500, "Internal Server Error")
