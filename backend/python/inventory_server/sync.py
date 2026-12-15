"""Entry point of the Sync profile: ``python -m inventory_server.sync``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main("sync"))
