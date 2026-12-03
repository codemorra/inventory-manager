"""Run the standalone Local qualification backend on an explicit data copy."""

import argparse
import json
import re
import socket
import sqlite3
import sys
from pathlib import Path
from zipfile import BadZipFile

import uvicorn

from .database import hold_storage_lock, load_migrations, prepare_database
from .exchange import export_archive, inspect_archive, restore_backup
from .http import create_app
from .persistence import LocalError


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
    for path in (root / "data", root / "data" / "inventory.db"):
        if path.is_symlink() or path.is_junction():
            raise ValueError("The copied data root must use regular local paths.")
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
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--port", type=int, default=0, help="Loopback port (0 selects a free port)")
    parser.add_argument("--api-token-file", type=Path, help="File containing a random API token")
    exchange = parser.add_mutually_exclusive_group()
    exchange.add_argument("--restore-backup", type=Path, metavar="ARCHIVE")
    exchange.add_argument("--inspect-archive", type=Path, metavar="ARCHIVE")
    exchange.add_argument("--export-archive", nargs=2, metavar=("INVENTORY_ID", "OUTPUT"))
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.data_root is None and args.inspect_archive is None:
        parser.error("--data-root is required for this operation")

    try:
        if args.inspect_archive is not None:
            print(inspect_archive(args.inspect_archive).model_dump_json())
            return 0
        token = args.api_token_file.read_text(encoding="ascii").strip() if args.api_token_file else None
        if token is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{32,}", token):
            raise ValueError("The API token must have at least 32 URL-safe characters.")
        root = args.data_root.resolve()
        config_directory = root / "config"
        if config_directory.is_symlink() or config_directory.is_junction():
            raise ValueError("The copied data root must use a regular config directory.")
        migrations = load_migrations(Path(__file__).resolve().parents[2] / "drizzle")
        with hold_storage_lock(root):
            validate_storage(root)
            database = root / "data" / "inventory.db"
            if args.restore_backup is not None:
                if database.parent.exists():
                    raise ValueError("Choose a fresh copied root for backup restore.")
                print(restore_backup(args.restore_backup, root, migrations).model_dump_json())
                return 0
            if args.export_archive is not None:
                if not database.is_file():
                    raise ValueError("The data root has no inventory database.")
                inventory_id, output = args.export_archive
                print(export_archive(root, inventory_id, Path(output)).model_dump_json())
                return 0
            state = prepare_database(database, migrations)
            serve(root, args.port, state, token)
    except (OSError, sqlite3.Error, ValueError, BadZipFile, LocalError, KeyError) as error:
        print(f"Local backend startup failed: {error}", file=sys.stderr)
        return 1
    return 0


def serve(root: Path, requested_port: int, state: str, api_token: str | None) -> None:
    """Run HTTP on the private IPv4 listener with forwarding headers disabled."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", requested_port))
        port = listener.getsockname()[1]
        config = uvicorn.Config(
            create_app(port, state, api_token, root),
            host="127.0.0.1",
            port=port,
            proxy_headers=False,
            access_log=False,
            loop="asyncio",
            http="h11",
            ws="none",
        )
        LocalServer(config).run(sockets=[listener])


if __name__ == "__main__":
    sys.exit(main())
