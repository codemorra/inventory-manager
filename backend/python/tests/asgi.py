"""Drive the ASGI application in-process without an HTTP client dependency."""

import asyncio
from pathlib import Path

from inventory_local.database import load_migrations, prepare_database
from inventory_local.http import create_app


BACKEND = Path(__file__).resolve().parents[2]
MIGRATIONS = load_migrations(BACKEND / "drizzle")
PORT = 41000
ORIGIN = f"http://127.0.0.1:{PORT}"
WRITE_HEADERS = {"origin": ORIGIN, "x-inventory-local": "1"}


def local_app(root: Path):
    """Create the Local API for a prepared database under ``root``."""
    prepare_database(root / "data" / "inventory.db", MIGRATIONS)
    return create_app(PORT, "existing", None, root)


def request(
    app, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None
) -> tuple[int, dict[str, str], bytes]:
    """Send one request and return status, lowercase headers and the complete body.

    A ``body``, even an empty one, is sent with its ``Content-Length``.
    """
    raw_headers = [(b"host", f"127.0.0.1:{PORT}".encode())]
    raw_headers += [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    if body is not None:
        raw_headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": raw_headers, "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", PORT),
    }
    messages = [{"type": "http.request", "body": body or b"", "more_body": False}]
    sent: list[dict] = []

    async def receive() -> dict:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    async def run() -> None:
        await app(scope, receive, send)

    asyncio.run(run())
    start = next(message for message in sent if message["type"] == "http.response.start")
    content = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    response_headers = {name.decode(): value.decode() for name, value in start["headers"]}
    return start["status"], response_headers, content
