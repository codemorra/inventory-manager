"""HTTP conventions of the Sync server's API under ``/api/``.

Errors are ``{"detail": {"code", "message"}}`` and never repeat the input; responses are never
cached; request bodies are limited to ``BODY_LIMIT``, sync messages under ``/api/v1/sync/`` to
``SYNC_BODY_LIMIT`` (the ``max_message_bytes`` the handshake announces). Behind trusted proxies a
plain listener serves the API only to requests the proxy forwarded as ``https``, so a credential
never travels unencrypted between the client and the proxy.
"""

import re

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

BODY_LIMIT = 64 * 1024
SYNC_BODY_LIMIT = 16 * 1024 * 1024
SYNC_PATHS = "/api/v1/sync/"
# Upload bodies are streamed to disk with a fixed buffer (``transfers``), so they are not limited here.
STREAMED_BODY = re.compile(r"/api/v1/uploads/[^/]+\Z")


class ApiError(Exception):
    """A refusal rendered as ``{"detail": {"code", "message"}}``."""

    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers


def error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status, headers=headers)


def install_errors(app: FastAPI) -> None:
    """Render refusals as ``detail.code/message``; validation errors never repeat the input."""

    @app.exception_handler(ApiError)
    def api_error(_request: Request, error: ApiError) -> JSONResponse:
        return error_response(error.status, error.code, str(error), error.headers)

    @app.exception_handler(RequestValidationError)
    def invalid(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return error_response(422, "invalid_request", "The request is not valid.")


class _TooLarge(Exception):
    pass


class ApiHeaders:
    """For ``/api/`` paths: refuse bodies over ``BODY_LIMIT`` (sync messages: ``SYNC_BODY_LIMIT``) with 413,
    except streamed upload bodies, and mark every response ``no-store``."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        started = False

        async def marked(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = [
                    *(item for item in message.get("headers", []) if item[0].lower() != b"cache-control"),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        if scope["method"] == "PATCH" and STREAMED_BODY.match(scope["path"]):
            await self.app(scope, receive, marked)
            return
        limit = SYNC_BODY_LIMIT if scope["path"].startswith(SYNC_PATHS) else BODY_LIMIT
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            await error_response(413, "body_too_large", "The request body is too large.")(scope, receive, marked)
            return
        received = 0

        async def limited() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _TooLarge()
            return message

        try:
            await self.app(scope, limited, marked)
        except _TooLarge:
            if started:
                raise
            await error_response(413, "body_too_large", "The request body is too large.")(scope, receive, marked)


class HttpsOnly:
    """Refuse ``/api/`` requests whose (forwarded) scheme is not ``https``; health stays reachable.

    Installed inside the proxy-header middleware, so the scheme is the one a trusted proxy forwarded;
    a request that did not come through a trusted proxy keeps the listener's plain ``http``.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/") and scope["scheme"] != "https":
            response = error_response(
                403, "https_required", "The API is served only over HTTPS through the configured proxy.",
                {"Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
