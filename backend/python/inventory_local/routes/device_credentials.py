"""The device credential of this installation: status, memory input, pairing and removal.

Writes are protected like every Local write (own origin and ``X-Inventory-Local``, or the API token).
No answer contains the secret.
"""

import asyncio
import logging
import ssl
from pathlib import Path

from fastapi import Request

from ..contract import ApiResponse, ApiRouter, error_response, read_json
from ..device_credentials import CredentialError, CredentialStore, PairingFailed, credential_from, pair_device

logger = logging.getLogger("inventory_local")
NO_STORE = {"Cache-Control": "no-store"}


def _status(store: CredentialStore) -> dict:
    current = store.current()
    return {
        "storage": store.kind, "persistent": store.persistent, "protected": store.protected,
        "credential": current.public() if current else None,
    }


def _refused(status: int, code: str, message: str) -> ApiResponse:
    return error_response(status, {"code": code, "message": message}, headers=NO_STORE)


def device_credential_routes(store: CredentialStore, ca_file: Path | None) -> ApiRouter:
    router = ApiRouter()

    @router.get("/device-credential")
    def status() -> ApiResponse:
        return ApiResponse(_status(store), headers=NO_STORE)

    @router.put("/device-credential")
    async def hold(request: Request) -> ApiResponse:
        body = await read_json(request)
        try:
            store.hold(credential_from(body))
        except CredentialError as error:
            return _refused(422, "invalid_device_credential", str(error))
        logger.info("Device credential entered for this session")
        return ApiResponse(_status(store), headers=NO_STORE)

    @router.post("/device-credential/pair")
    async def pair(request: Request) -> ApiResponse:
        body = await read_json(request)
        fields = body if isinstance(body, dict) else {}
        origin, code, name = fields.get("origin"), fields.get("code"), fields.get("name")
        if not all(isinstance(value, str) and value for value in (origin, code, name)):
            return _refused(422, "invalid_pairing_request", "Pairing needs origin, code and name.")
        try:
            credential = await asyncio.to_thread(pair_device, origin, code, name, ca_file)
        except PairingFailed as error:
            return _refused(502 if error.code in ("redirect_refused", "invalid_response") else 409, error.code, str(error))
        except CredentialError as error:
            return _refused(422, "invalid_server_origin", str(error))
        except ssl.SSLError as error:
            logger.warning("Pairing failed: server certificate not trusted", extra={"origin": origin})
            return _refused(502, "server_certificate_untrusted", f"The server's certificate is not trusted ({error.reason}).")
        except OSError as error:
            logger.warning("Pairing failed: server unreachable", extra={"origin": origin})
            return _refused(502, "server_unreachable", f"The server cannot be reached ({type(error).__name__}).")
        try:
            await asyncio.to_thread(store.save, credential)
        except OSError as error:
            logger.error("Device credential could not be stored", extra={"device": credential.device_id})
            return _refused(500, "device_credential_unsaved", f"The device credential could not be stored ({type(error).__name__}).")
        logger.info("Device paired", extra={"device": credential.device_id, "origin": credential.origin})
        return ApiResponse(_status(store), headers=NO_STORE)

    @router.delete("/device-credential")
    async def clear() -> ApiResponse:
        await asyncio.to_thread(store.clear)
        logger.info("Device credential removed")
        return ApiResponse(_status(store), headers=NO_STORE)

    return router
