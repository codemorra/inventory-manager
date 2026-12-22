"""Device API of the Sync server under ``/api/v1/``.

A device pairs anonymously with a pairing code from the operator CLI and then uses only the device
routes (file transfers in ``transfers``, sync in ``sync_api``) with ``Authorization: Bearer <device-id>.<secret>``. The account comes only from the verified
device credential, re-read on every request. Failed pairings and device authentications are limited
per client address (a forwarded one only from a trusted proxy). Errors and headers follow ``http``.
"""

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine

from . import devices
from .accounts import AccountError
from .configuration import DEFAULT_MAX_TRANSFERS
from .devices import Device, DeviceRevoked
from .files import FileStore
from .http import ApiError, error_response
from .replacements import Replacements
from .sync_api import add_sync_routes
from .transfers import TransferSlots, add_file_routes

WINDOW_SECONDS = 600
PAIRING_FAILURES_PER_ADDRESS = 10
DEVICE_FAILURES_PER_ADDRESS = 20
logger = logging.getLogger("inventory_server.api")


class AddressLimiter:
    """Failures per client address within a sliding window, in memory.

    At most ``capacity`` addresses are tracked; when more arrive, the least recently failed are
    forgotten first, so memory stays bounded under address spraying.
    """

    def __init__(self, limit: int, window: float, capacity: int = 10_000):
        self.limit = limit
        self.window = window
        self.capacity = capacity
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, address: str) -> int | None:
        """Seconds until ``address`` may try again, or ``None`` if it may now."""
        with self._lock:
            times = self._prune(address, time.monotonic())
            if times is None or len(times) < self.limit:
                return None
            return max(1, int(times[0] + self.window - time.monotonic()) + 1)

    def failure(self, address: str) -> None:
        with self._lock:
            now = time.monotonic()
            times = self._prune(address, now)
            if times is None:
                if len(self._failures) >= self.capacity:
                    del self._failures[next(iter(self._failures))]
                times = self._failures[address] = deque()
            else:
                # Re-insert to keep the dictionary ordered by the latest failure.
                self._failures[address] = self._failures.pop(address)
            times.append(now)

    def _prune(self, address: str, now: float) -> deque[float] | None:
        times = self._failures.get(address)
        if times is None:
            return None
        while times and times[0] <= now - self.window:
            times.popleft()
        if not times:
            del self._failures[address]
            return None
        return times


@dataclass(frozen=True, slots=True)
class Access:
    """What the device API needs: the database, the originals, transfer slots, the replacement service and
    the per-address limiters."""

    engine: Engine
    files: FileStore | None = None
    slots: TransferSlots = field(default_factory=lambda: TransferSlots(DEFAULT_MAX_TRANSFERS))
    replacements: Replacements | None = None
    pairing_limiter: AddressLimiter = field(default_factory=lambda: AddressLimiter(PAIRING_FAILURES_PER_ADDRESS, WINDOW_SECONDS))
    device_limiter: AddressLimiter = field(default_factory=lambda: AddressLimiter(DEVICE_FAILURES_PER_ADDRESS, WINDOW_SECONDS))


class Pairing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str
    name: str


def _device_view(device: Device) -> dict:
    return {
        "id": device.id, "name": device.name, "created_at": device.created_at, "last_seen_at": device.last_seen_at,
        "revoked_at": device.revoked_at,
    }


def client_address(request: Request) -> str:
    """The client address; a forwarded one only from a trusted proxy (see ``ProxyHeadersMiddleware``)."""
    return request.client.host if request.client else "unknown"


def device_router(access: Access) -> APIRouter:
    """Routes of the device API, bound to ``access``."""
    router = APIRouter(prefix="/api/v1")

    def limited_address(request: Request, limiter: AddressLimiter) -> str:
        address = client_address(request)
        retry = limiter.retry_after(address)
        if retry is not None:
            raise ApiError(429, "too_many_attempts", "Too many failed attempts; try again later.", {"Retry-After": str(retry)})
        return address

    # Anonymous: the code is the credential.
    @router.post("/devices/pair")
    def pair(body: Pairing, request: Request) -> dict:
        address = limited_address(request, access.pairing_limiter)
        paired = devices.redeem(access.engine, body.code, body.name)
        if paired is None:
            access.pairing_limiter.failure(address)
            logger.warning("Pairing refused", extra={"client": address})
            raise ApiError(403, "pairing_code_invalid", "The pairing code is not valid.")
        logger.info("Device paired", extra={"account": paired.device.account_id, "device": paired.device.id, "client": address})
        return {"device": _device_view(paired.device), "account_id": paired.device.account_id, "credential": paired.credential}

    def current_device(request: Request) -> Device:
        address = limited_address(request, access.device_limiter)
        device = devices.authenticate(access.engine, request.headers.get("authorization"))
        if device is None:
            access.device_limiter.failure(address)
            raise ApiError(401, "not_authenticated", "A valid device credential is required.")
        return device

    @router.get("/device")
    def whoami(device: Device = Depends(current_device)) -> dict:
        return {"device": _device_view(device), "account_id": device.account_id}

    @router.post("/device/rotate")
    def rotate(device: Device = Depends(current_device)) -> dict:
        credential = devices.rotate(access.engine, device)
        logger.info("Device secret rotated", extra={"account": device.account_id, "device": device.id})
        return {"credential": credential}

    add_file_routes(router, access.files, access.slots, current_device)
    add_sync_routes(router, access.engine, current_device, access.replacements)
    return router


def install_device_errors(app: FastAPI) -> None:
    """Render device refusals: a late revocation as 401, an invalid device name as 422."""

    @app.exception_handler(DeviceRevoked)
    def revoked(_request: Request, _error: DeviceRevoked) -> JSONResponse:
        return error_response(401, "not_authenticated", "A valid device credential is required.")

    @app.exception_handler(AccountError)
    def account_error(_request: Request, error: AccountError) -> JSONResponse:
        return error_response(422 if error.code == "invalid_device_name" else 409, error.code, str(error))
