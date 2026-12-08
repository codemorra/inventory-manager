"""Local API routes over the domain services and the SQLite adapter."""

from pathlib import Path

from ..attachments import ManagedOriginals
from ..contract import ApiRouter
from ..sqlite import SqliteStore
from .attachments import attachment_routes
from .fields import field_routes
from .groups import group_routes
from .inventories import inventory_routes
from .items import item_routes
from .preferences import preference_routes
from .templates import template_routes


def local_routes(root: Path, store: SqliteStore, originals: ManagedOriginals) -> ApiRouter:
    """Mount the ported API under ``/api``."""
    router = ApiRouter(prefix="/api")
    router.include_router(group_routes(store))
    router.include_router(inventory_routes(store))
    router.include_router(template_routes(store))
    router.include_router(field_routes(store))
    router.include_router(item_routes(store))
    router.include_router(attachment_routes(originals, store))
    router.include_router(preference_routes(root, store))
    return router
