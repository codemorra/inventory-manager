import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import BACKEND, ORIGIN, WRITE_HEADERS, local_app, request
from inventory_local.version import application_version
from inventory_local.web import accepts_html, static_file

DEV = "http://localhost:5173"


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.frontend = self.work / "frontend"
        (self.frontend / "assets").mkdir(parents=True)
        (self.frontend / "index.html").write_text("<!doctype html><title>UI</title>")
        (self.frontend / "assets" / "app.js").write_text("console.log(1);")
        (self.frontend / ".secret").write_text("hidden")
        (self.frontend / "logo.png").write_bytes(b"png")


class StaticRulesTest(Fixture):
    def test_files_resolve_like_serve_static_without_index_or_dotfiles(self) -> None:
        self.assertEqual(static_file(self.frontend, "/assets/app.js"), (self.frontend / "assets" / "app.js").resolve())
        (self.work / "outside.txt").write_text("outside")
        (self.frontend / "link.txt").symlink_to(self.work / "outside.txt")
        for path in ("/", "/assets", "/assets/", "/assets/app.js/", "/.secret", "/assets/../index.html",
                     "/assets//app.js", "/link.txt", "/missing", "/a\0b", "assets/app.js"):
            with self.subTest(path=path):
                self.assertIsNone(static_file(self.frontend, path))

    def test_html_negotiation_follows_express(self) -> None:
        cases = {
            None: True, "text/html": True, "*/*": True, "text/*;q=0.5": True,
            "text/html,application/xhtml+xml,*/*;q=0.8": True, "application/json": False,
            "text/html;q=0, */*": False, "text/html;level=1": False, "": False,
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(accepts_html(header), expected)


class FrontendModeTest(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.app = local_app(self.work / "root", frontend=self.frontend)

    def get(self, path: str, method: str = "GET", **headers: str):
        return request(self.app, method, path, headers=headers)

    def test_browser_routes_get_the_index_only_for_html_clients(self) -> None:
        for path in ("/", "/settings", "/settings//", "/inventories/a/items", "/inventories/a/fields/"):
            with self.subTest(path=path):
                status, headers, body = self.get(path, accept="text/html")
                self.assertEqual((status, body), (200, b"<!doctype html><title>UI</title>"))
                self.assertEqual(headers["cache-control"], "no-cache")
                self.assertIn("default-src 'self'", headers["content-security-policy"])
                # The attachment preview shows fetched images as blob URLs.
                self.assertIn("img-src 'self' blob:", headers["content-security-policy"])
        for path, accept in (("/", "application/json"), ("/inventories/a", "text/html"),
                             ("/inventories", "text/html"), ("/api/unknown", "text/html")):
            with self.subTest(path=path, accept=accept):
                status, _, body = self.get(path, accept=accept)
                self.assertEqual((status, json.loads(body)), (404, {"detail": "Not Found"}))
        self.assertEqual(self.get("/", "POST", **WRITE_HEADERS)[0], 404)

    def test_built_files_are_served_and_hidden_files_are_not(self) -> None:
        status, headers, body = self.get("/assets/app.js")
        self.assertEqual((status, body), (200, b"console.log(1);"))
        self.assertEqual(headers["cache-control"], "public, max-age=0")
        self.assertEqual(self.get("/logo.png")[2], b"png")
        status, headers, body = self.get("/assets/app.js", "HEAD")
        self.assertEqual((status, body, headers["content-length"]), (200, b"", "15"))
        for path in ("/.secret", "/assets/", "/assets", "/index.html/"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, accept="application/json")[0], 404)

    def test_operational_routes_stay_outside_the_prefix(self) -> None:
        for path in ("/health", "/health/", "/api/health"):
            with self.subTest(path=path):
                status, headers, body = self.get(path)
                self.assertEqual((status, json.loads(body)), (200, {"status": "ok"}))
        # Uvicorn drops HEAD bodies; in process only the status is observable.
        self.assertEqual(self.get("/api/health", "HEAD")[0], 200)
        for path in ("/docs", "/redoc", "/api/docs", "/api/redoc"):
            with self.subTest(path=path):
                status, headers, body = self.get(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
                self.assertIn("default-src 'none'", headers["content-security-policy"])
                self.assertIn(b"/api/docs-assets/", body)
        self.assertEqual(self.get("/api/docs-assets/swagger-init.js")[0], 200)
        self.assertEqual(self.get("/docs-assets/swagger-init.js", accept="text/html")[0], 404)
        self.assertEqual(self.get("/api/docs-assets/.hidden")[0], 404)
        root = json.loads(self.get("/openapi.json")[2])
        self.assertEqual(root, json.loads(self.get("/api/openapi.json")[2]))
        self.assertEqual(list(root), ["openapi", "info", "paths", "components", "servers"])
        self.assertEqual(root["info"]["version"], application_version())
        self.assertEqual(root["servers"], [{"url": "/api"}])
        self.assertEqual(self.get("/inventories")[0], 404)
        self.assertEqual(self.get("/backups")[1].get("cache-control"), None)


class UnprefixedModeTest(unittest.TestCase):
    def test_without_a_frontend_the_api_also_answers_at_the_root(self) -> None:
        with TemporaryDirectory() as directory:
            app = local_app(Path(directory))
            for count, prefix in enumerate(("", "/api")):
                with self.subTest(prefix=prefix):
                    status, _, body = request(app, "GET", f"{prefix}/inventories/")
                    self.assertEqual((status, len(json.loads(body))), (200, count))
                    status, headers, _ = request(app, "GET", f"{prefix}/backups")
                    self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
                    self.assertEqual(request(app, "GET", f"{prefix}/docs")[0], 200)
                    self.assertEqual(json.loads(request(app, "GET", f"{prefix}/health")[2]), {"status": "ok"})
                    status, _, _ = request(
                        app, "POST", f"{prefix}/inventories", headers={**WRITE_HEADERS, "content-type": "application/json"},
                        body=b'{"name":"Root"}',
                    )
                    self.assertEqual(status, 201)
            self.assertEqual(request(app, "GET", "/")[0], 404)
            self.assertEqual(len(json.loads(request(app, "GET", "/inventories")[2])), 2)


class DevOriginTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_cors_is_granted_only_to_configured_origins(self) -> None:
        app = local_app(self.root, dev_origins=frozenset({DEV}))
        status, headers, _ = request(app, "GET", "/api/health", headers={"origin": DEV})
        self.assertEqual(status, 200)
        self.assertEqual(headers["access-control-allow-origin"], DEV)
        self.assertEqual(headers["vary"], "Origin")
        self.assertEqual(headers["access-control-expose-headers"], "X-Inventory-Generation")
        _, headers, _ = request(app, "GET", "/api/health", headers={"origin": "http://localhost:5174"})
        self.assertNotIn("access-control-allow-origin", headers)
        self.assertEqual(headers["vary"], "Origin")
        status, headers, body = request(app, "OPTIONS", "/api/inventories", headers={
            "origin": DEV, "access-control-request-method": "POST",
            "access-control-request-headers": "content-type,x-inventory-local",
        })
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(headers["access-control-allow-origin"], DEV)
        self.assertEqual(headers["access-control-allow-methods"], "DELETE,GET,HEAD,OPTIONS,PATCH,POST,PUT")
        self.assertEqual(headers["access-control-allow-headers"], "content-type,x-inventory-local")
        self.assertEqual(headers["vary"], "Origin, Access-Control-Request-Headers")
        self.assertNotIn("x-inventory-generation", headers)

    def test_dev_origins_write_only_with_the_local_header(self) -> None:
        app = local_app(self.root, dev_origins=frozenset({DEV}))
        body = b'{"name":"Dev"}'
        json_type = {"content-type": "application/json"}
        status, headers, _ = request(app, "POST", "/api/inventories", headers={**json_type, "origin": DEV}, body=body)
        self.assertEqual((status, headers["access-control-allow-origin"]), (403, DEV))
        for origin in (DEV, ORIGIN):
            status, _, _ = request(
                app, "POST", "/api/inventories", headers={**json_type, "origin": origin, "x-inventory-local": "1"},
                body=body,
            )
            self.assertEqual(status, 201)
        default = local_app(self.root)
        status, headers, _ = request(
            default, "POST", "/api/inventories", headers={**json_type, "origin": DEV, "x-inventory-local": "1"},
            body=body,
        )
        self.assertEqual(status, 403)
        self.assertNotIn("access-control-allow-origin", headers)
        self.assertEqual(request(default, "OPTIONS", "/api/inventories", headers={"origin": DEV})[0], 404)
        self.assertEqual(len(json.loads(request(app, "GET", "/api/inventories")[2])), 2)

    def test_the_option_accepts_only_loopback_http_origins(self) -> None:
        for value in ("https://localhost:5173", "http://example.test:5173", "http://localhost:99999",
                      "http://localhost:5173/", "http://127.0.0.1:05173"):
            with self.subTest(origin=value):
                failed = subprocess.run(
                    [sys.executable, "-m", "inventory_local", "--data-root", str(self.root), "--dev-origin", value],
                    cwd=BACKEND / "python", capture_output=True, text=True, timeout=15,
                    env={**os.environ, "INVENTORY_PORT": "1"},
                )
                self.assertEqual(failed.returncode, 2)
                self.assertIn("--dev-origin must be an http loopback origin", failed.stderr)


if __name__ == "__main__":
    unittest.main()
