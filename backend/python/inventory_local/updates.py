"""Manual update check against the project's public GitHub releases (port of ``updates/service.ts``)."""

import asyncio
import logging
import ssl
import sys
import time
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Protocol

from inventory_domain import json_values
from inventory_domain.updates import is_newer, release_tag, retry_time, version_parts

REPOSITORY = "codemorra/inventory-manager"
API_URL = f"https://api.github.com/repos/{REPOSITORY}"
DEADLINE = 7.0
CHUNK_SIZE = 65536
# A frozen OpenSSL keeps the certificate paths of its build machine, so the
# distribution bundle is loaded explicitly; SSL_CERT_FILE and SSL_CERT_DIR still apply.
CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/cert.pem",
)
logger = logging.getLogger(__name__)


class Reply(Protocol):
    """The part of ``http.client.HTTPResponse`` the check uses."""

    status: int
    headers: Message

    def read(self, amount: int) -> bytes: ...

    def close(self) -> None: ...


Transport = Callable[[urllib.request.Request, float], Reply]


class _ReturnEveryStatus(urllib.request.HTTPErrorProcessor):
    """Hand every status to the caller, so a redirect fails the check instead of being followed."""

    def http_response(self, request: urllib.request.Request, response):  # type: ignore[no-untyped-def]
        return response

    https_response = http_response


def tls_context() -> ssl.SSLContext:
    """Verify certificates and host names with the system trust store.

    Raises:
        ssl.SSLError: A found CA bundle cannot be read.
    """
    context = ssl.create_default_context()
    if sys.platform.startswith("linux"):
        bundle = next((path for path in CA_BUNDLES if Path(path).is_file()), None)
        if bundle is not None:
            context.load_verify_locations(cafile=bundle)
    return context


def github_transport(context: ssl.SSLContext) -> Transport:
    """Open requests directly, like ``fetch`` without proxy settings, and never follow redirects."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context), _ReturnEveryStatus(),
    )
    return lambda request, timeout: opener.open(request, timeout=timeout)


def _header(headers: Message, name: str) -> str | None:
    """Combine repeated headers like ``Headers.get``."""
    values = headers.get_all(name)
    return ", ".join(values) if values else None


class UpdateChecker:
    """Unauthenticated checker for the fixed public repository.

    Concurrent calls share one check; GitHub's retry deadlines are kept only in memory.
    The check never modifies application data.
    """

    def __init__(
        self, current_version: str, transport: Transport | None = None, *,
        clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
        deadline: float = DEADLINE,
    ):
        """
        Args:
            current_version: The application version captured at build time.
            transport: Opens a request with a socket timeout; by default HTTPS with system trust.
            clock: Wall-clock seconds, for GitHub's retry times.
            monotonic: Seconds for the deadline that covers the complete check.
            deadline: Seconds for the complete check, including response-body reads.
        """
        self.current_version = current_version
        self._transport = transport
        self._clock = clock
        self._monotonic = monotonic
        self._deadline = deadline
        self._blocked_until = 0.0
        self._pending: asyncio.Future[dict] | None = None

    async def check(self) -> dict:
        """Report the release state; a waiter's cancellation leaves the shared check running."""
        if self._pending is None:
            pending = self._pending = asyncio.ensure_future(self._run())

            def clear(_future: asyncio.Future) -> None:
                if self._pending is pending:
                    self._pending = None

            pending.add_done_callback(clear)
        return await asyncio.shield(self._pending)

    async def _run(self) -> dict:
        base = {"current_version": self.current_version}
        if self._clock() < self._blocked_until:
            return {**base, "status": "rate_limited"}
        try:
            # The thread also stops at the deadline, but a blocked read only after its socket timeout.
            result = await asyncio.wait_for(
                asyncio.to_thread(self._query, self._monotonic() + self._deadline), self._deadline,
            )
        except Exception:
            logger.debug("Update check failed", exc_info=True)
            return {**base, "status": "failed"}
        return {**base, **result}

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise TimeoutError("The update check exceeded its deadline.")
        return remaining

    def _retry(self, response: Reply) -> float | None:
        return retry_time(response.status, lambda name: _header(response.headers, name), self._clock())

    def _github(self, path: str, deadline: float) -> Reply:
        """Query a fixed path below the project's API URL and retain a rate-limit deadline."""
        request = urllib.request.Request(f"{API_URL}{path}", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"InventoryManager/{self.current_version}",
            "X-GitHub-Api-Version": "2026-03-10",
        })
        if self._transport is None:
            self._transport = github_transport(tls_context())
        response = self._transport(request, self._remaining(deadline))
        retry = self._retry(response)
        if retry is not None:
            self._blocked_until = retry
        return response

    def _body(self, response: Reply, deadline: float) -> str:
        chunks: list[bytes] = []
        while True:
            self._remaining(deadline)
            chunk = response.read(CHUNK_SIZE)
            if not chunk:
                break
            chunks.append(chunk)
        # Like ``Response.json``: UTF-8 with replacement and without a byte order mark.
        return b"".join(chunks).decode("utf-8", "replace").removeprefix("﻿")

    def _query(self, deadline: float) -> dict:
        version_parts(self.current_version)
        response = self._github("/releases/latest", deadline)
        try:
            if response.status == 404:
                response.close()
                # A private, renamed or missing repository can also return 404. Confirm
                # public repository availability before reporting that no release exists.
                response = self._github("", deadline)
                if 200 <= response.status < 300:
                    return {"status": "no_release"}
            elif 200 <= response.status < 300:
                tag = release_tag(json_values.loads(self._body(response, deadline)))
                version = tag[1:]
                return {
                    "status": "available" if is_newer(version, self.current_version) else "current",
                    "latest_version": version,
                    # Construct a project-owned link rather than trusting a URL in an API response.
                    "release_url": f"https://github.com/{REPOSITORY}/releases/tag/{tag}",
                }
            return {"status": "rate_limited" if self._retry(response) is not None else "failed"}
        finally:
            response.close()
