"""Local API routes over the domain services and the SQLite adapter."""

from pathlib import Path

from ..attachments import ManagedOriginals
from ..automatic import AutomaticBackups
from ..backups import BackupCatalog
from ..contract import ApiRouter
from ..exports import Exports
from ..imports import Imports
from ..restores import Restores
from ..runtime import StorageOperations
from ..table_imports import TableImports
from ..sqlite import SqliteStore
from .attachments import attachment_routes
from .backups import backup_routes
from .exchange import exchange_routes
from .fields import field_routes
from .groups import group_routes
from .inventories import inventory_routes
from .items import item_routes
from .preferences import preference_routes
from .table_imports import table_import_routes
from .templates import template_routes


def local_routes(
    root: Path, store: SqliteStore, originals: ManagedOriginals, exports: Exports, imports: Imports,
    tables: TableImports, catalog: BackupCatalog, restores: Restores, operations: StorageOperations,
    automatic: AutomaticBackups,
) -> ApiRouter:
    """Mount the ported API under ``/api``."""
    router = ApiRouter(prefix="/api")
    router.include_router(group_routes(store))
    router.include_router(inventory_routes(store))
    router.include_router(template_routes(store))
    router.include_router(field_routes(store))
    router.include_router(item_routes(store))
    router.include_router(attachment_routes(originals, store))
    router.include_router(exchange_routes(exports, imports))
    router.include_router(table_import_routes(tables))
    router.include_router(preference_routes(root, store))
    router.include_router(backup_routes(catalog, restores, operations, automatic))
    return router
