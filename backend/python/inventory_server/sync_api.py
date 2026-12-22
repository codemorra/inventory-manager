"""Sync routes of the device API under ``/api/v1/sync/``.

JSON messages of sync contract 1 (``contracts/sync/spec.md`` section 11): every request authenticates
with the device bearer and works on the device's own account only. A message body is read completely
before any database work and parsed strictly (``parse_message``); requests without a body name the
contract in the query. Answers carry ``contract``; a refusal is ``{"status": "error", "error": code, …}``
with an HTTP status by what the device does next. Authentication and revocation keep the device API's
``401``.
"""

import logging
import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.exc import OperationalError
from starlette.concurrency import run_in_threadpool

from inventory_domain.sync.canonical import ContractError, parse_message
from inventory_domain.sync.protocol import ERRORS

from . import sync_compaction, sync_operations, sync_service
from .devices import Device
from .http import ApiError
from .replacements import Replacements
from .sync_service import CONTRACTS, Answer, error

logger = logging.getLogger("inventory_server.sync")
# HTTP status by the next step of an error code (``protocol.ERRORS``): the device must fix or update
# itself (400), its binding, cursor or read set is no longer valid (410), the confirmed state
# conflicts with the request (409), or the server is busy (503). An unknown replacement means
# comparing again (410).
STATUS_BY_ACTION = {
    "fix": 400, "update": 400, "rejoin": 410, "snapshot": 410, "restart-snapshot": 410, "compare": 410, "retry": 503,
}
CONFLICT = 409
RETRY_SECONDS = 1
# PostgreSQL states of a lock wait or serialization conflict that a retry resolves.
BUSY_STATES = {"55P03", "40001", "40P01"}


def respond(answer: Answer) -> Response:
    code = answer.error
    status = 200 if code is None else STATUS_BY_ACTION.get(ERRORS.get(code, ""), CONFLICT)
    headers = {"Retry-After": str(answer.retry_after or RETRY_SECONDS)} if code == "busy" else None
    return Response(answer.body(), status_code=status, media_type="application/json", headers=headers)


def _busy(failure: OperationalError) -> bool:
    driver = failure.orig
    if isinstance(driver, sqlite3.OperationalError):
        return driver.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
    return getattr(driver, "sqlstate", None) in BUSY_STATES


async def _message(request: Request) -> dict | Answer:
    """The parsed message body, or the refusal of a malformed one or an unsupported contract."""
    try:
        message = parse_message(await request.body())
    except ContractError:
        return error("invalid-message")
    if not isinstance(message, dict):
        return error("invalid-message")
    contract = message.get("contract")
    if not isinstance(contract, int) or isinstance(contract, bool) or contract < 1:
        return error("invalid-message")
    return message


def _contract(request: Request) -> Answer | None:
    """Refuse a body-less request whose ``contract`` query parameter is missing or unsupported."""
    value = request.query_params.get("contract")
    if value is None or not value.isdigit() or len(value) > 16:
        return error("invalid-message")
    if int(value) not in CONTRACTS:
        return error("unsupported-contract", contracts=list(CONTRACTS))
    return None


def add_sync_routes(router: APIRouter, engine, current_device, replacements: Replacements | None = None) -> None:
    """Add the sync routes to the device ``router``.

    Args:
        engine: The server database.
        current_device: The dependency that authenticates the device bearer.
        replacements: The replacement service; without it the replacement routes answer ``503 unavailable``.
    """

    def finish(device: Device, route: str, answer: Answer) -> Response:
        if answer.error is not None:
            logger.info(
                "Sync request refused", extra={"account": device.account_id, "device": device.id, "route": route, "error": answer.error},
            )
        return respond(answer)

    async def run(device: Device, route: str, work, *args) -> Response:
        try:
            answer = await run_in_threadpool(work, *args)
        except OperationalError as failure:
            if not _busy(failure):
                raise
            answer = error("busy")
        return finish(device, route, answer)

    async def body(request: Request, device: Device, route: str) -> dict | Response:
        """The parsed message of a supported contract, or the response refusing it."""
        message = await _message(request)
        if isinstance(message, Answer):
            return finish(device, route, message)
        if message["contract"] not in CONTRACTS:
            return finish(device, route, error("unsupported-contract", contracts=list(CONTRACTS)))
        return message

    def service() -> Replacements:
        if replacements is None:
            raise ApiError(503, "unavailable", "Replacements of account data are not available.")
        return replacements

    @router.post("/sync/hello")
    async def hello(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await _message(request)
        if isinstance(message, Answer):
            return finish(device, "hello", message)
        return await run(device, "hello", sync_service.hello, engine, device, message)

    @router.post("/sync/operations")
    async def operations(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await _message(request)
        if isinstance(message, Answer):
            return finish(device, "operations", message)
        if message["contract"] not in CONTRACTS:
            return finish(device, "operations", error("unsupported-contract", contracts=list(CONTRACTS)))
        return await run(device, "operations", sync_operations.operate, engine, device, message)

    @router.post("/sync/confirm")
    async def confirm(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await _message(request)
        if isinstance(message, Answer):
            return finish(device, "confirm", message)
        if message["contract"] not in CONTRACTS:
            return finish(device, "confirm", error("unsupported-contract", contracts=list(CONTRACTS)))
        return await run(device, "confirm", sync_compaction.confirm, engine, device, message)

    @router.get("/sync/feed")
    async def feed(request: Request, device: Device = Depends(current_device)) -> Response:
        refused = _contract(request)
        if refused is not None:
            return finish(device, "feed", refused)
        return await run(device, "feed", sync_service.feed_page, engine, device.account_id, request.query_params.get("cursor"))

    @router.get("/sync/snapshot")
    async def snapshot(request: Request, device: Device = Depends(current_device)) -> Response:
        refused = _contract(request)
        page = request.query_params.get("page", "1")
        if refused is None and (not page.isdigit() or len(page) > 9 or int(page) < 1):
            refused = error("invalid-message")
        if refused is not None:
            return finish(device, "snapshot", refused)
        return await run(
            device, "snapshot", sync_service.snapshot_page, engine, device.account_id, request.query_params.get("snapshot"),
            int(page),
        )

    # Replacement of account data (contract section 11.7).

    @router.post("/sync/replacements")
    async def start_replacement(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await body(request, device, "replacements")
        if isinstance(message, Response):
            return message
        return await run(device, "replacements", service().start, device, message)

    @router.post("/sync/replacements/stage")
    async def stage_replacement(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await body(request, device, "replacements/stage")
        if isinstance(message, Response):
            return message
        return await run(device, "replacements/stage", service().stage, device, message)

    @router.post("/sync/replacements/activate")
    async def activate_replacement(request: Request, device: Device = Depends(current_device)) -> Response:
        message = await body(request, device, "replacements/activate")
        if isinstance(message, Response):
            return message
        return await run(device, "replacements/activate", service().activate, device, message)

    @router.get("/sync/replacements")
    async def replacement_status(request: Request, device: Device = Depends(current_device)) -> Response:
        refused = _contract(request)
        if refused is not None:
            return finish(device, "replacements", refused)
        return await run(device, "replacements", service().status, device, request.query_params.get("replacement_id"))
