"""Run the standalone Local qualification backend on an explicit data copy."""

import argparse
import json
import re
import socket
import sqlite3
import sys
from pathlib import Path

import uvicorn

from .database import hold_storage_lock, load_migrations, prepare_database
from .http import create_app


class LocalServer(uvicorn.Server):
    """Report the bound port after Uvicorn has started accepting connections."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Publish readiness only after application and listener initialization."""
        await super().startup(sockets)
        if self.started:
            print(json.dumps({"event": "ready", "port": self.config.port}), flush=True)


def validate_storage(root: Path) -> None:
    """Reject custom storage locations in the qualification backend."""
    config_directory = root / "config"
    if (config_directory / ".restore-journal.json").exists():
        raise ValueError("Finish the legacy restore before copying the data root.")
    settings = config_directory / "settings.json"
    if settings.exists():
        document = json.loads(settings.read_bytes())
        if not isinstance(document, dict) or document.get("storage"):
            raise ValueError("Use a copied data root with the default storage locations.")


def main() -> int:
    """Validate the copied database and serve it on IPv4 loopback until shutdown."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0, help="Loopback port (0 selects a free port)")
    parser.add_argument("--api-token-file", type=Path, help="File containing a random API token")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    try:
        token = args.api_token_file.read_text(encoding="ascii").strip() if args.api_token_file else None
        if token is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{32,}", token):
            raise ValueError("The API token must have at least 32 URL-safe characters.")
        root = args.data_root.resolve()
        migrations = load_migrations(Path(__file__).resolve().parents[2] / "drizzle")
        with hold_storage_lock(root), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            validate_storage(root)
            state = prepare_database(root / "data" / "inventory.db", migrations)
            listener.bind(("127.0.0.1", args.port))
            port = listener.getsockname()[1]
            config = uvicorn.Config(
                create_app(port, state, token),
                host="127.0.0.1",
                port=port,
                proxy_headers=False,
                access_log=False,
                loop="asyncio",
                http="h11",
                ws="none",
            )
            LocalServer(config).run(sockets=[listener])
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"Local backend startup failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
