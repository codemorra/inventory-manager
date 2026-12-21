"""The transport port of the sync client and its HTTPS implementation.

A transport sends one request to the bound server and returns the complete answer. The HTTPS
transport contacts only the bound origin, verifies the certificate against the system trust store
plus the optional own CA file, follows no redirect, reads at most ``limit`` answer bytes and sends the
device credential, which is itself only ever sent to the origin it was issued for.
"""

import http.client
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from ..device_credentials import CredentialError, CredentialStore, tls_context

TIMEOUT = 60


class TransportError(Exception):
    """The request may or may not have reached the server; its outcome is unknown."""


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


class Transport(Protocol):
    def request(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
        limit: int,
    ) -> Response:
        """Send one request with the device credential.

        Args:
            path: Absolute path with query below the origin.
            limit: The most answer bytes accepted.

        Raises:
            TransportError: No complete answer was received.
        """
        ...


class HttpsTransport:
    """``http.client`` over TLS to the bound origin with the credential from ``credentials``."""

    def __init__(self, origin: str, credentials: CredentialStore, ca_file: Path | None = None, timeout: float = TIMEOUT):
        self.origin = origin
        self.credentials = credentials
        self.context = tls_context(ca_file)
        self.timeout = timeout

    def request(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
        limit: int,
    ) -> Response:
        credential = self.credentials.current()
        if credential is None:
            raise CredentialError("No device credential is available.")
        sent = {**(headers or {}), "authorization": credential.authorization(self.origin)}
        parts = urlsplit(self.origin)
        connection = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=self.timeout, context=self.context)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            content = response.read(limit + 1)
            answer_headers = {name.lower(): value for name, value in response.getheaders()}
        except (OSError, http.client.HTTPException) as error:
            raise TransportError(f"The server request failed: {type(error).__name__}.") from error
        finally:
            connection.close()
        if len(content) > limit:
            raise TransportError("The server answer exceeds the size limit.")
        if 300 <= response.status < 400:
            raise TransportError("The server answered with a redirect; sync only uses the bound origin.")
        return Response(response.status, answer_headers, content)
