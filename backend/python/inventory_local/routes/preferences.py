"""Application settings (read-only) and saved table views."""

import json
from pathlib import Path

from fastapi import Request, Response

from inventory_domain.views import list_views, parse_view_update, read_view, update_view

from ..contract import ApiRouter, read_json
from ..sqlite import SqliteStore
from .responses import view_response
from .transactions import in_transaction


def preference_routes(root: Path, store: SqliteStore) -> ApiRouter:
    router = ApiRouter()

    @router.get("/application-settings")
    def settings(response: Response) -> dict:
        path = root / "config" / "settings.json"
        document = json.loads(path.read_bytes()) if path.exists() else {}
        response.headers["Cache-Control"] = "no-store"
        return {
            "version": 1,
            "revision": document.get("revision", 0),
            "preferences": {
                "language": "system", "theme": "system", "accent": "turquoise",
                "attachmentWarnings": "show", **document.get("preferences", {}),
            },
        }

    # ``Cache-Control: no-store`` for views is added by the app middleware, also on errors.
    @router.get("/inventory-view-preferences")
    def all_views() -> list[dict]:
        with store.transaction() as tx:
            return [view_response(view) for view in list_views(tx)]

    @router.get("/inventories/{inventory_id}/view-preferences")
    def get_view(inventory_id: str) -> dict:
        with store.transaction() as tx:
            return view_response(read_view(tx, inventory_id))

    @router.put("/inventories/{inventory_id}/view-preferences")
    async def put_view(inventory_id: str, request: Request) -> dict:
        data = parse_view_update(await read_json(request))
        return await in_transaction(store, lambda tx: view_response(update_view(tx, inventory_id, data)))

    return router
