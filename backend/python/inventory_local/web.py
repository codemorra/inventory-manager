"""Offline API documentation and the production frontend, as ``routes/docs.ts`` and ``frontend-serving.ts`` serve them."""

import re
import sys
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response

from inventory_domain import json_values

from .contract import ApiResponse, ApiRouter, error_response

DOCS_POLICY = "; ".join((
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "worker-src 'self' blob:",
    "base-uri 'none'",
    "frame-ancestors 'none'",
))
# Kept in addition to Express (D38): the qualification UI loads only same-origin code.
# Attachment previews display fetched images through ``blob:`` URLs.
INDEX_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
}
# Like ``express.static``, which marks every file for revalidation.
STATIC_HEADERS = {"Cache-Control": "public, max-age=0"}
BROWSER_ROUTE = re.compile(r"/(?:settings|inventories/[^/]+/(?:items|fields))?/*")
API_BASE = "/api"


def static_file(directory: Path, path: str) -> Path | None:
    """Resolve a request path like ``serve-static`` without index files, redirects or dotfiles.

    Returns:
        A regular file inside ``directory``, or ``None`` when the request falls through.
    """
    if not path.startswith("/") or path.endswith("/") or "\0" in path:
        return None
    parts = path[1:].split("/")
    if any(not part or part in {".", ".."} or part.startswith(".") or "\\" in part for part in parts):
        return None
    root = directory.resolve()
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
    except (OSError, ValueError):
        return None
    return resolved


def accepts_html(header: str | None) -> bool:
    """Decide like Express ``request.accepts("html")`` (negotiator).

    The most specific matching range decides, then the higher quality; ranges with
    parameters other than ``q`` never match a plain ``text/html``.
    """
    if header is None:
        return True
    best: tuple[int, float] | None = None
    for entry in header.split(","):
        media, *parameters = (part.strip() for part in entry.split(";"))
        kind, _, subtype = media.lower().partition("/")
        if not subtype or kind not in {"text", "*"} or subtype not in {"html", "*"}:
            continue
        quality = 1.0
        extra = False
        for parameter in parameters:
            name, _, value = parameter.partition("=")
            if name.strip().lower() != "q":
                extra = True
                continue
            try:
                quality = float(value.strip())
            except ValueError:
                quality = 0.0
        if extra:
            continue
        rank = (4 if kind == "text" else 0) | (2 if subtype == "html" else 0), quality
        if best is None or rank > best:
            best = rank
    return best is not None and best[1] > 0


def documentation(specification: Path, version: str) -> bytes:
    """Render the versioned OpenAPI document for the ``/api`` mount, like the Express router."""
    document = json_values.loads(specification.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("info"), dict):
        raise ValueError("The OpenAPI document is invalid.")
    document["info"] = {**document["info"], "version": version}
    document["servers"] = [{"url": API_BASE}]
    return json_values.dumps(document).encode()


def docs_routes(document: bytes, assets: Path | None) -> ApiRouter:
    """Serve ``openapi.json`` and its offline browser interfaces, with ``assets`` also their files."""
    router = ApiRouter()
    assets_path = f"{API_BASE}/docs-assets"

    @router.get("/openapi.json")
    def openapi() -> Response:
        return Response(document, media_type=ApiResponse.media_type)

    if assets is not None:
        directory = assets

        @router.get("/docs-assets/{path:path}")
        def asset(path: str) -> Response:
            found = static_file(directory, "/" + path)
            if found is None:
                return error_response(404, "Not Found")
            return FileResponse(found, headers=STATIC_HEADERS)

    def page(body: str) -> Response:
        return Response(
            body, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": DOCS_POLICY},
        )

    # Keep the documentation and any interactive API requests on the application origin.
    @router.get("/docs")
    def swagger() -> Response:
        return page(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Inventory Manager API</title>
<link rel="stylesheet" href="{assets_path}/swagger-ui/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="{assets_path}/swagger-ui/swagger-ui-bundle.js"></script>
<script src="{assets_path}/swagger-init.js"></script>
</body></html>""")

    @router.get("/redoc")
    def redoc() -> Response:
        return page(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Inventory Manager API</title></head>
<body><redoc spec-url="{API_BASE}/openapi.json"></redoc>
<script src="{assets_path}/redoc/redoc.standalone.js"></script>
</body></html>""")

    return router


def serve_frontend(app: FastAPI, directory: Path, is_api: Callable[[str], bool]) -> None:
    """Serve built files, then the known browser routes to HTML clients, after all API routes.

    Raises:
        ValueError: The directory has no ``index.html``.
    """
    index = directory / "index.html"
    if not index.is_file():
        raise ValueError("The packaged frontend index is missing.")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def frontend(request: Request) -> Response:
        path = request.scope["path"]
        if not is_api(path):
            found = static_file(directory, path)
            if found is not None:
                return FileResponse(found, headers=STATIC_HEADERS)
            accept = request.headers.getlist("accept")
            if BROWSER_ROUTE.fullmatch(path) and accepts_html(", ".join(accept) if accept else None):
                return FileResponse(index, headers=INDEX_HEADERS)
        return error_response(404, "Not Found")


def docs_directory() -> Path:
    """Locate ``openapi.json`` and ``docs-assets``: bundled in a package, else the TypeScript sources."""
    here = Path(__file__).resolve()
    return here.parent / "docs" if getattr(sys, "frozen", False) else here.parents[2] / "src"
