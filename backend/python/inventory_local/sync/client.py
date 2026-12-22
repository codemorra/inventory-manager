"""Sync and file requests of the device API (``/api/v1/sync/…``, ``/api/v1/uploads``, ``/api/v1/files``).

Answers are parsed strictly (``parse_message``). A sync answer is returned as its JSON object, also a
refusal ``{"status": "error", "error": code, …}``; an answer that is no sync answer (``401``, a server
error without a sync body) raises.
"""

import json
from typing import Any
from urllib.parse import urlencode

from inventory_domain.sync.canonical import ContractError, canonical_bytes, parse_message

from .transport import Response, Transport, TransportError

CONTRACT = 1
# Answer size limit before the handshake announced one, and for small file protocol answers.
SMALL_ANSWER = 64 * 1024
# Feed and snapshot pages may exceed ``max_message_bytes`` by the page envelope; their documents fit it.
DEFAULT_MESSAGE_BYTES = 16 * 1024 * 1024
JSON = {"content-type": "application/json", "accept": "application/json"}
# The longest wait a ``Retry-After`` header can impose.
RETRY_AFTER_MAX = 3600


def retry_after(headers: dict[str, str]) -> float | None:
    """The delay in seconds a ``Retry-After`` header names (delta seconds only), capped at ``RETRY_AFTER_MAX``."""
    value = headers.get("retry-after")
    if value is None or not value.strip().isdigit():
        return None
    return float(min(int(value.strip()), RETRY_AFTER_MAX))


class Unauthorized(Exception):
    """The server refused the device credential (revoked, suspended, locked account or unknown)."""


class FileRefused(Exception):
    """The file protocol refused a request; ``code`` is the server's code or the HTTP status.

    ``retry_after`` is the delay a ``Retry-After`` header named, if any.
    """

    def __init__(self, status: int, code: str, retry_after: float | None = None):
        super().__init__(f"The server refused the file request: {code} ({status}).")
        self.status = status
        self.code = code
        self.retry_after = retry_after


class SyncClient:
    """Typed requests of one run over a transport."""

    def __init__(self, transport: Transport, max_message_bytes: int = DEFAULT_MESSAGE_BYTES):
        self.transport = transport
        self.max_message_bytes = max_message_bytes
        # The ``Retry-After`` of the last sync answer, for a ``busy`` refusal.
        self.retry_after: float | None = None

    def _answer(self, response: Response) -> dict[str, Any]:
        if response.status == 401:
            raise Unauthorized()
        self.retry_after = retry_after(response.headers)
        try:
            answer = parse_message(response.body)
        except ContractError as error:
            raise TransportError(f"The server answer ({response.status}) is not a sync answer.") from error
        if not isinstance(answer, dict) or not isinstance(answer.get("status"), str):
            raise TransportError(f"The server answer ({response.status}) is not a sync answer.")
        return answer

    def _post(self, path: str, message: dict[str, Any]) -> dict[str, Any]:
        body = canonical_bytes({"contract": CONTRACT, **message})
        return self._answer(self.transport.request("POST", path, headers=JSON, body=body, limit=self._limit()))

    def _get(self, path: str, query: dict[str, Any]) -> dict[str, Any]:
        target = f"{path}?{urlencode({'contract': CONTRACT, **query})}"
        return self._answer(self.transport.request("GET", target, headers={"accept": "application/json"}, limit=self._limit()))

    def _limit(self) -> int:
        # Pages carry up to ``max_page_objects`` documents; a page may thus be larger than one message.
        return 4 * self.max_message_bytes

    def hello(self, capabilities: list[str], account_data: dict | None) -> dict[str, Any]:
        return self._post("/api/v1/sync/hello", {
            "contracts": [CONTRACT], "capabilities": capabilities, "requires": [], "account_data": account_data,
        })

    def feed(self, cursor: str) -> dict[str, Any]:
        return self._get("/api/v1/sync/feed", {"cursor": cursor})

    def snapshot(self, snapshot: str | None = None, page: int = 1) -> dict[str, Any]:
        query = {} if snapshot is None else {"snapshot": snapshot, "page": page}
        return self._get("/api/v1/sync/snapshot", query)

    def operation(self, message: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/v1/sync/operations", message)

    def confirm(self, cursor: str, sequence: int) -> dict[str, Any]:
        return self._post("/api/v1/sync/confirm", {"cursor": cursor, "sequence": sequence})

    # Replacement of account data (contract section 11.7).

    def start_replacement(self, replacement_id: str, account_data: dict, head: int) -> dict[str, Any]:
        return self._post("/api/v1/sync/replacements", {
            "replacement_id": replacement_id, "account_data": account_data, "head": head,
        })

    def stage_replacement(self, replacement_id: str, page: int, documents: list[dict]) -> dict[str, Any]:
        return self._post("/api/v1/sync/replacements/stage", {
            "replacement_id": replacement_id, "page": page, "documents": documents,
        })

    def activate_replacement(self, replacement_id: str, pages: int, objects: int, digest: str) -> dict[str, Any]:
        return self._post("/api/v1/sync/replacements/activate", {
            "replacement_id": replacement_id, "pages": pages, "objects": objects, "digest": digest,
        })

    def replacement_status(self, replacement_id: str) -> dict[str, Any]:
        return self._get("/api/v1/sync/replacements", {"replacement_id": replacement_id})

    # File protocol (``backend/python/README.md`` "Server files").

    def _file_answer(self, response: Response, *expected: int) -> dict[str, Any]:
        if response.status == 401:
            raise Unauthorized()
        try:
            answer = json.loads(response.body) if response.body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            answer = {}
        if response.status not in expected:
            detail = answer.get("detail") if isinstance(answer, dict) else None
            code = detail.get("code") if isinstance(detail, dict) and isinstance(detail.get("code"), str) else None
            if code is None and isinstance(answer, dict) and isinstance(answer.get("error"), str):
                code = answer["error"]
            raise FileRefused(response.status, code or str(response.status), retry_after(response.headers))
        return answer if isinstance(answer, dict) else {}

    def create_upload(self, sha256: str, byte_size: int) -> dict[str, Any]:
        """``{"status": "present"}`` or ``{"status": "created", "upload": {"id", "offset", …}}``."""
        body = json.dumps({"sha256": sha256, "byte_size": byte_size}).encode()
        response = self.transport.request("POST", "/api/v1/uploads", headers=JSON, body=body, limit=SMALL_ANSWER)
        return self._file_answer(response, 200, 201)

    def append_upload(self, upload_id: str, offset: int, chunk: bytes) -> int:
        """Send bytes at ``offset``; returns the confirmed offset (also after ``409 offset_mismatch``)."""
        response = self.transport.request(
            "PATCH", f"/api/v1/uploads/{upload_id}", limit=SMALL_ANSWER, body=chunk,
            headers={"upload-offset": str(offset), "content-type": "application/offset+octet-stream"},
        )
        if response.status == 409 and "upload-offset" in response.headers:
            return int(response.headers["upload-offset"])
        self._file_answer(response, 204)
        return int(response.headers["upload-offset"])

    def upload_offset(self, upload_id: str) -> int:
        response = self.transport.request("HEAD", f"/api/v1/uploads/{upload_id}", limit=SMALL_ANSWER)
        self._file_answer(response, 200, 204)
        return int(response.headers["upload-offset"])

    def complete_upload(self, upload_id: str) -> None:
        response = self.transport.request("POST", f"/api/v1/uploads/{upload_id}/complete", limit=SMALL_ANSWER)
        self._file_answer(response, 200)

    def file_range(self, sha256: str, start: int, length: int) -> bytes:
        """Bytes ``start`` to ``start + length - 1`` of the account's original with that SHA-256."""
        response = self.transport.request(
            "GET", f"/api/v1/files/{sha256}", headers={"range": f"bytes={start}-{start + length - 1}"}, limit=length,
        )
        self._file_answer(response, 206)
        return response.body
