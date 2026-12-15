"""Drive the ASGI application in-process without an HTTP client dependency."""

import asyncio
import logging
from pathlib import Path

from inventory_local.backups import cleanup_backup_workspaces
from inventory_local.database import load_migrations, prepare_database
from inventory_local.http import create_app
from inventory_local.paths import LocalPaths
from inventory_local.storage import prepare_storage


BACKEND = Path(__file__).resolve().parents[2]
MIGRATIONS = load_migrations(BACKEND / "drizzle")
PORT = 41000
ORIGIN = f"http://127.0.0.1:{PORT}"
WRITE_HEADERS = {"origin": ORIGIN, "x-inventory-local": "1"}


def local_app(root: Path, database: Path | None = None):
    """Create the Local API for a prepared database under ``root``, as the process start does."""
    base = LocalPaths.for_root(root, database)
    paths = prepare_storage(base, lambda error: logging.getLogger("inventory_local").error(
        "Storage relocation could not be completed", exc_info=error,
    ))
    cleanup_backup_workspaces(paths)
    prepare_database(paths.database, MIGRATIONS)
    return create_app(PORT, "existing", None, paths, base, MIGRATIONS)


def run_app(application, sent: list[dict]) -> None:
    """Run the app; an error re-raised after the 500 response was sent is what the server logs."""
    try:
        asyncio.run(application)
    except Exception:
        if not any(message["type"] == "http.response.start" for message in sent):
            raise


def request(
    app, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None
) -> tuple[int, dict[str, str], bytes]:
    """Send one request and return status, lowercase headers and the complete body.

    A ``body``, even an empty one, is sent with its ``Content-Length``; ``path`` may carry a query.
    """
    path, _, query = path.partition("?")
    raw_headers = [(b"host", f"127.0.0.1:{PORT}".encode())]
    raw_headers += [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    if body is not None:
        raw_headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": raw_headers, "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", PORT),
    }
    messages = [{"type": "http.request", "body": body or b"", "more_body": False}]
    sent: list[dict] = []
    finished = asyncio.Event()

    async def receive() -> dict:
        if messages:
            return messages.pop(0)
        # Like a real client, stay connected until the response is complete;
        # Starlette cancels streamed bodies once it sees a disconnect.
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            finished.set()

    async def run() -> None:
        await app(scope, receive, send)

    run_app(run(), sent)
    start = next(message for message in sent if message["type"] == "http.response.start")
    content = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    response_headers = {name.decode(): value.decode() for name, value in start["headers"]}
    return start["status"], response_headers, content
