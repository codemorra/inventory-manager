"""Entry point of the Full profile: ``python -m inventory_server.full``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main("full"))
