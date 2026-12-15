import asyncio
import io
import json
import math
import ssl
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from email.utils import format_datetime
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import local_app, request
from inventory_domain.updates import is_newer, release_tag, retry_time, version_parts
from inventory_local.updates import API_URL, UpdateChecker, github_transport, tls_context

NOW = 1_800_000_000.0


class Reply:
    def __init__(self, status: int, body: bytes = b"", headers: tuple[tuple[str, str], ...] = (), on_read=None):
        self.status = status
        self.headers = Message()
        for name, value in headers:
            self.headers[name] = value
        self.body = io.BytesIO(body)
        self.on_read = on_read
        self.closed = False

    def read(self, amount: int) -> bytes:
        if self.on_read is not None:
            self.on_read()
        return self.body.read(amount)

    def close(self) -> None:
        self.closed = True


class GitHub:
    """Answer requests with prepared replies and record them."""

    def __init__(self, *replies: Reply | BaseException):
        self.replies = list(replies)
        self.requests: list[urllib.request.Request] = []

    def __call__(self, outgoing: urllib.request.Request, timeout: float) -> Reply:
        self.requests.append(outgoing)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def release(tag: str = "v1.10.0", **changes: object) -> Reply:
    return Reply(200, json.dumps({"tag_name": tag, "draft": False, "prerelease": False, **changes}).encode())


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


class UpdateRulesTest(unittest.TestCase):
    def test_versions_compare_numerically_in_exact_format(self) -> None:
        self.assertEqual(version_parts("1.10.0"), (1, 10, 0))
        for invalid in ("1.1", "1.1.0\n", "v1.1.0", "1.1.0-beta", "１.1.0"):
            with self.subTest(version=invalid), self.assertRaises(ValueError):
                version_parts(invalid)
        self.assertTrue(is_newer("1.10.0", "1.9.0"))
        self.assertFalse(is_newer("1.1.0", "1.1.0"))
        self.assertFalse(is_newer("2.0.0", "10.0.0"))

    def test_releases_need_a_final_version_tag(self) -> None:
        self.assertEqual(release_tag({"tag_name": "v1.2.0", "draft": False, "prerelease": False, "x": 1}), "v1.2.0")
        for invalid in (
            {"tag_name": "v1.2.0\n", "draft": False, "prerelease": False},
            {"tag_name": "1.2.0", "draft": False, "prerelease": False},
            {"tag_name": "v1.2.0", "draft": True, "prerelease": False},
            {"tag_name": "v1.2.0", "prerelease": False},
            {"tag_name": "v1.2.0", "draft": False, "prerelease": 0},
            ["v1.2.0"],
        ):
            with self.subTest(release=invalid), self.assertRaises(ValueError):
                release_tag(invalid)

    def test_retry_times_follow_github_headers(self) -> None:
        later = format_datetime(datetime.fromtimestamp(NOW + 300, UTC), usegmt=True)
        earlier = format_datetime(datetime.fromtimestamp(NOW - 300, UTC), usegmt=True)
        cases = (
            (200, {"retry-after": "5"}, None),
            (403, {}, None),
            (403, {"x-ratelimit-remaining": "1"}, None),
            (403, {"x-ratelimit-remaining": "0"}, NOW + 60),
            # Like Number(""), an empty value means no pause.
            (403, {"retry-after": ""}, NOW),
            (429, {"retry-after": "120"}, NOW + 120),
            (429, {"retry-after": "-5"}, NOW),
            (429, {"retry-after": "0x10"}, NOW + 16),
            (429, {"retry-after": later}, NOW + 300),
            (429, {"retry-after": earlier}, NOW),
            (429, {"retry-after": "soon"}, NOW + 60),
            (429, {"retry-after": "10", "x-ratelimit-reset": str(int(NOW) + 900)}, NOW + 900),
            (429, {"x-ratelimit-reset": "Infinity"}, NOW + 60),
        )
        for status, headers, expected in cases:
            with self.subTest(status=status, headers=headers):
                result = retry_time(status, headers.get, NOW)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertTrue(math.isclose(result, expected), result)


class UpdateCheckerTest(unittest.IsolatedAsyncioTestCase):
    def checker(self, *replies: Reply | BaseException, version: str = "1.9.0", **options) -> tuple[UpdateChecker, GitHub]:
        github = GitHub(*replies)
        options.setdefault("clock", Clock(NOW))
        return UpdateChecker(version, github, **options), github

    async def test_published_releases_are_compared_with_the_installed_version(self) -> None:
        reply = release()
        checker, github = self.checker(reply)
        result = await checker.check()
        self.assertEqual(list(result.items()), [
            ("current_version", "1.9.0"), ("status", "available"), ("latest_version", "1.10.0"),
            ("release_url", "https://github.com/codemorra/inventory-manager/releases/tag/v1.10.0"),
        ])
        [sent] = github.requests
        self.assertEqual(sent.full_url, f"{API_URL}/releases/latest")
        self.assertEqual(sent.header_items(), [
            ("Accept", "application/vnd.github+json"), ("User-agent", "InventoryManager/1.9.0"),
            ("X-github-api-version", "2026-03-10"),
        ])
        self.assertTrue(reply.closed)
        checker, _ = self.checker(release("v1.9.0", html_url="https://example.invalid/"))
        self.assertEqual(await checker.check(), {
            "current_version": "1.9.0", "status": "current", "latest_version": "1.9.0",
            "release_url": "https://github.com/codemorra/inventory-manager/releases/tag/v1.9.0",
        })

    async def test_missing_releases_are_confirmed_by_the_repository(self) -> None:
        missing = Reply(404)
        checker, github = self.checker(missing, Reply(200, b"{}"))
        self.assertEqual(await checker.check(), {"current_version": "1.9.0", "status": "no_release"})
        self.assertEqual([sent.full_url for sent in github.requests], [f"{API_URL}/releases/latest", API_URL])
        self.assertTrue(missing.closed)
        for repository, status in (
            (Reply(404), "failed"),
            (Reply(403, headers=(("X-RateLimit-Remaining", "0"),)), "rate_limited"),
        ):
            with self.subTest(status=status):
                checker, _ = self.checker(Reply(404), repository)
                self.assertEqual((await checker.check())["status"], status)

    async def test_rate_limits_pause_checks_until_the_retry_time(self) -> None:
        clock = Clock(NOW)
        checker, github = self.checker(Reply(429, headers=(("Retry-After", "30"),)), release(), clock=clock)
        self.assertEqual((await checker.check())["status"], "rate_limited")
        clock.now = NOW + 29
        self.assertEqual(await checker.check(), {"current_version": "1.9.0", "status": "rate_limited"})
        self.assertEqual(len(github.requests), 1)
        clock.now = NOW + 30
        self.assertEqual((await checker.check())["status"], "available")
        self.assertEqual(len(github.requests), 2)

    async def test_unusable_answers_fail_the_check(self) -> None:
        cases = {
            "forbidden": Reply(403),
            "redirect": Reply(302, headers=(("Location", "https://example.invalid/"),)),
            "server error": Reply(500),
            "invalid JSON": Reply(200, b"{"),
            "prerelease": release(prerelease=True),
            "transport": urllib.error.URLError("unreachable"),
            "certificate": ssl.SSLCertVerificationError("certificate verify failed"),
        }
        for name, reply in cases.items():
            with self.subTest(name):
                checker, github = self.checker(reply)
                self.assertEqual(await checker.check(), {"current_version": "1.9.0", "status": "failed"})
                self.assertEqual(len(github.requests), 1)
        checker, github = self.checker(release(), version="1.9")
        self.assertEqual(await checker.check(), {"current_version": "1.9", "status": "failed"})
        self.assertEqual(github.requests, [])

    async def test_the_deadline_covers_body_reads(self) -> None:
        elapsed = Clock(0.0)

        def slow_read() -> None:
            elapsed.now += 8

        reply = release()
        reply.on_read = slow_read
        checker, _ = self.checker(reply, monotonic=elapsed)
        # The body arrives within the deadline, its end only after it.
        self.assertEqual((await checker.check())["status"], "failed")
        self.assertTrue(reply.closed)

    async def test_a_blocked_check_fails_at_the_deadline_and_concurrent_calls_share_it(self) -> None:
        entered, release_reply = threading.Event(), threading.Event()

        def blocked(_request: urllib.request.Request, _timeout: float) -> Reply:
            entered.set()
            release_reply.wait(5)
            return release()

        checker = UpdateChecker("1.9.0", blocked, deadline=0.2)
        try:
            first, second = await asyncio.gather(checker.check(), checker.check())
        finally:
            release_reply.set()
        self.assertTrue(entered.is_set())
        self.assertEqual(first, {"current_version": "1.9.0", "status": "failed"})
        self.assertIs(first, second)

    async def test_the_route_reports_the_check_without_caching(self) -> None:
        with TemporaryDirectory() as directory:
            checker, _ = self.checker(release(), version="1.1.0")
            app = local_app(Path(directory), updates=checker)
            status, headers, body = await asyncio.to_thread(request, app, "GET", "/api/application-update")
            self.assertEqual(status, 200)
            self.assertEqual(headers["cache-control"], "no-store")
            self.assertEqual(json.loads(body)["status"], "available")
            status, headers, _ = await asyncio.to_thread(request, app, "GET", "/api/application-update/latest")
            self.assertEqual(status, 404)
            self.assertNotIn("cache-control", headers)


class TransportTest(unittest.TestCase):
    def test_redirects_are_returned_instead_of_followed_and_tls_is_verified(self) -> None:
        paths: list[str] = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                paths.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        context = tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                transport = github_transport(context)
                reply = transport(urllib.request.Request(f"http://127.0.0.1:{server.server_port}/start"), 5)
                reply.close()
            finally:
                server.shutdown()
        self.assertEqual(reply.status, 302)
        self.assertEqual(paths, ["/start"])


if __name__ == "__main__":
    unittest.main()
