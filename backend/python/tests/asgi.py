"""Drive the ASGI application in-process without an HTTP client dependency."""

import asyncio
import logging
from pathlib import Path

from inventory_local.backups import cleanup_backup_workspaces
from inventory_local.database import load_migrations
from inventory_local.migration import prepare_database
from inventory_local.http import create_app
from inventory_local.paths import LocalPaths
from inventory_local.storage import prepare_storage


BACKEND = Path(__file__).resolve().parents[2]
MIGRATIONS = load_migrations(BACKEND / "drizzle")
PORT = 41000
ORIGIN = f"http://127.0.0.1:{PORT}"
WRITE_HEADERS = {"origin": ORIGIN, "x-inventory-local": "1"}


def local_app(root: Path, database: Path | None = None, **options):
    """Create the Local API for a prepared database under ``root``, as the process start does.

    ``options`` are passed to ``create_app``.
    """
    base = LocalPaths.for_root(root, database)
    paths = prepare_storage(base, lambda error: logging.getLogger("inventory_local").error(
        "Storage relocation could not be completed", exc_info=error,
    ))
    cleanup_backup_workspaces(paths)
    prepare_database(paths.database, MIGRATIONS)
    return create_app(PORT, options.pop("api_token", None), paths, base, MIGRATIONS, **options)


def run_app(application, sent: list[dict]) -> None:
    """Run the app; an error re-raised after the 500 response was sent is what the server logs."""
    try:
        asyncio.run(application)
    except Exception:
        if not any(message["type"] == "http.response.start" for message in sent):
            raise


def request(
    app, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
    client: str = "127.0.0.1",
) -> tuple[int, dict[str, str], bytes]:
    """Send one request and return status, lowercase headers and the complete body.

    A ``body``, even an empty one, is sent with its ``Content-Length``; ``path`` may carry a query.
    ``client`` is the peer address the server sees.
    """
    sent: list[dict] = []
    run_app(exchange(app, method, path, sent, headers=headers, body=body, client=client), sent)
    return response(sent)


def response(sent: list[dict]) -> tuple[int, dict[str, str], bytes]:
    """Return status, lowercase headers and body of the sent response messages."""
    start = next(message for message in sent if message["type"] == "http.response.start")
    content = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    response_headers = {name.decode(): value.decode() for name, value in start["headers"]}
    return start["status"], response_headers, content


async def exchange(
    app, method: str, path: str, sent: list[dict], *, headers: dict[str, str] | None = None,
    body: bytes | None = None, client: str = "127.0.0.1",
) -> None:
    """Send one request on the running loop and collect the response messages in ``sent``."""
    path, _, query = path.partition("?")
    given = {name.lower() for name in headers or {}}
    # A caller-supplied ``host`` replaces the default instead of being sent twice.
    raw_headers = [] if "host" in given else [(b"host", f"127.0.0.1:{PORT}".encode())]
    raw_headers += [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    if body is not None:
        raw_headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": raw_headers, "client": (client, 50000),
        "server": ("127.0.0.1", PORT),
    }
    messages = [{"type": "http.request", "body": body or b"", "more_body": False}]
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

    await app(scope, receive, send)
