"""Read-only settings and views needed by the existing frontend at startup."""

import json
from pathlib import Path

from fastapi import Response

from ..contract import ApiRouter
from ..sqlite import SqliteStore
from .responses import view_response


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

    @router.get("/inventory-view-preferences")
    def list_views(response: Response) -> list[dict]:
        response.headers["Cache-Control"] = "no-store"
        with store.transaction() as tx:
            return [view_response(view) for view in tx.views.list()]

    return router
