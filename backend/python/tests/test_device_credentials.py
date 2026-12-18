"""Device credential stores, the desktop handoff and pairing of a Local installation with a server."""

import http.client
import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from inventory_local.__main__ import watch_parent
from inventory_local.device_credentials import (
    CredentialError, CredentialStore, DesktopStore, DeviceCredential, FileStore, PairingFailed, credential_from,
    pair_device, server_origin,
)

from asgi import WRITE_HEADERS, local_app, request

PYTHON = Path(__file__).resolve().parents[1]
DEVICE = "0f8fad5b-d9cb-469f-a165-70867728950e"
SECRET = "S" * 43
CREDENTIAL = f"{DEVICE}.{SECRET}"
ORIGIN = "https://inventory.example.org"


def document(**values) -> dict:
    return {"origin": ORIGIN, "credential": CREDENTIAL, "account_id": None, **values}


def make_certificate(folder: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1, which is its own CA."""
    certificate, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
         "-keyout", str(key), "-out", str(certificate)],
        check=True, capture_output=True, timeout=30,
    )
    return certificate, key


class CredentialTest(unittest.TestCase):
    def test_origins_are_https_only_and_normalized(self) -> None:
        self.assertEqual(server_origin("https://Inventory.Example.org:443"), ORIGIN)
        self.assertEqual(server_origin("https://127.0.0.1:8443"), "https://127.0.0.1:8443")
        for value in ("http://inventory.example.org", "https://inventory.example.org/", "https://u@x.org", "ftp://x", "x"):
            with self.subTest(value), self.assertRaises(CredentialError):
                server_origin(value)

    def test_a_credential_is_sent_only_to_its_own_origin_and_never_shown(self) -> None:
        credential = credential_from(document())
        self.assertEqual((credential.device_id, credential.origin), (DEVICE, ORIGIN))
        self.assertEqual(credential.authorization("https://INVENTORY.example.org:443"), f"Bearer {CREDENTIAL}")
        for other in ("https://evil.example", "https://inventory.example.org:8443", "http://inventory.example.org"):
            with self.subTest(other), self.assertRaises(CredentialError):
                credential.authorization(other)
        self.assertNotIn(SECRET, repr(credential) + json.dumps(credential.public()))
        for broken in (document(credential="x"), document(credential=CREDENTIAL + "x"), document(origin="http://x"), [],
                       document(account_id=1)):
            with self.subTest(broken=broken), self.assertRaises(CredentialError):
                credential_from(broken)

    def test_memory_input_is_lost_with_the_process(self) -> None:
        store = CredentialStore()
        store.hold(credential_from(document()))
        self.assertEqual(store.current().device_id, DEVICE)
        self.assertEqual((store.persistent, store.protected), (False, None))
        self.assertIsNone(CredentialStore().current())


@unittest.skipUnless(os.name == "posix", "owner-only file checks are POSIX")
class FileStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / "device-credential.json"

    def test_a_saved_credential_is_private_and_read_after_a_restart(self) -> None:
        store = FileStore(self.path)
        self.assertIsNone(store.current())
        store.save(credential_from(document()))
        self.assertEqual((store.persistent, store.protected), (True, False))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(FileStore(self.path).current(), credential_from(document()))
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), [self.path.name])
        store.clear()
        self.assertFalse(self.path.exists())

    def test_a_file_readable_by_others_or_malformed_is_refused(self) -> None:
        self.path.write_text(json.dumps(document()))
        for mode in (0o640, 0o604, 0o620):
            with self.subTest(mode=oct(mode)), self.assertRaisesRegex(CredentialError, "owner only"):
                self.path.chmod(mode)
                FileStore(self.path)
        self.path.chmod(0o600)
        self.assertEqual(FileStore(self.path).current().device_id, DEVICE)
        self.path.write_text("not json")
        with self.assertRaisesRegex(CredentialError, "not valid JSON"):
            FileStore(self.path)
        self.path.unlink()
        self.path.mkdir(mode=0o700)
        with self.assertRaisesRegex(CredentialError, "regular file"):
            FileStore(self.path)


class DesktopHandoffTest(unittest.TestCase):
    def test_the_host_hands_over_the_credential_and_reports_how_it_is_stored(self) -> None:
        events = []
        store = DesktopStore(events.append)
        self.assertEqual((store.persistent, store.protected), (None, None))
        store.receive({"type": "credential-storage", "persistent": True, "protected": True})
        store.receive({"type": "device-credential", **document()})
        self.assertEqual((store.current().device_id, store.persistent, store.protected), (DEVICE, True, True))
        replacement = credential_from(document(credential=f"{DEVICE}.{'T' * 43}"))
        store.save(replacement)
        self.assertEqual(events, [{"event": "device-credential-store", **replacement.document()}])
        self.assertEqual(store.current(), replacement)
        # Without a keychain the host keeps an owner-only plain file and reports it as unprotected.
        store.receive({"type": "credential-storage", "persistent": True, "protected": False})
        self.assertEqual((store.current(), store.persistent, store.protected), (replacement, True, False))
        # Storing failed: the credential stays in memory only.
        store.receive({"type": "credential-storage", "persistent": False, "protected": None})
        self.assertEqual((store.current(), store.persistent), (replacement, False))
        store.clear()
        self.assertEqual((events[-1], store.current()), ({"event": "device-credential-clear"}, None))
        self.assertEqual((store.persistent, store.protected), (None, None))
        for message in (
            {"type": "something-else"}, {"type": "credential-storage", "persistent": "yes"},
            {"type": "credential-storage", "persistent": True, "protected": 1},
        ):
            with self.subTest(message=message), self.assertRaises(CredentialError):
                store.receive(message)

    def test_the_parent_pipe_carries_control_lines_and_ends_with_eof(self) -> None:
        received = []
        read, write = os.pipe()
        closed = Event()
        watcher = threading.Thread(target=watch_parent, args=(read, closed, received.append))
        watcher.start()
        lines = [json.dumps({"type": "device-credential", **document()}), "not json " + SECRET, "[]", ""]
        with self.assertLogs("inventory_local", "WARNING") as logged:
            os.write(write, ("\n".join(lines) + "\n").encode())
            os.close(write)
            watcher.join(timeout=10)
        os.close(read)
        self.assertTrue(closed.is_set())
        self.assertEqual(received, [{"type": "device-credential", **document()}])
        self.assertEqual(len(logged.records), 2)
        self.assertNotIn(SECRET, repr([record.__dict__ for record in logged.records]))


@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class PairingTest(unittest.TestCase):
    """Pairing against a real Sync server process with TLS and its own test CA."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.certificate, cls.key = make_certificate(cls.folder)
        root = cls.folder / "server"
        environment = {**os.environ}
        environment.pop("INVENTORY_DATABASE_URL", None)
        cls.process = subprocess.Popen(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(root), "--port", "0",
             "--tls-cert-file", str(cls.certificate), "--tls-key-file", str(cls.key)],
            cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
        )
        cls.addClassCleanup(cls.stop)
        with ThreadPoolExecutor(max_workers=1) as threads:
            line = threads.submit(cls.process.stdout.readline).result(timeout=30)
        cls.origin = f"https://127.0.0.1:{json.loads(line)['port']}"
        cls.root, cls.environment = root, environment
        assert cls.command("bootstrap", "home").returncode == 0

    @classmethod
    def command(cls, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(cls.root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env=cls.environment,
        )

    @classmethod
    def stop(cls) -> None:
        cls.process.terminate()
        cls.process.wait(timeout=15)
        cls.process.stdout.close()
        cls.process.stderr.close()

    def pairing_code(self) -> str:
        result = self.command("pairing-code", "create", "home")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split(": ", 1)[1].split(" ")[0]

    def test_a_trusted_server_pairs_the_device_and_its_credential_works(self) -> None:
        credential = pair_device(self.origin, self.pairing_code(), "Laptop", self.certificate)
        self.assertEqual(credential.origin, self.origin)
        context = ssl.create_default_context(cafile=str(self.certificate))
        connection = http.client.HTTPSConnection("127.0.0.1", int(self.origin.rsplit(":", 1)[1]), context=context, timeout=10)
        connection.request("GET", "/api/v1/device", headers={"authorization": credential.authorization(self.origin)})
        response = connection.getresponse()
        self.assertEqual((response.status, json.load(response)["device"]["id"]), (200, credential.device_id))
        connection.close()
        with self.assertRaises(PairingFailed) as refused:
            pair_device(self.origin, "AAAA-AAAA-AAAA-AAAA", "Laptop", self.certificate)
        self.assertEqual(refused.exception.code, "pairing_code_invalid")

    def test_an_untrusted_certificate_is_refused_before_the_code_is_sent(self) -> None:
        code = self.pairing_code()
        with self.assertRaises(ssl.SSLCertVerificationError):
            pair_device(self.origin, code, "Laptop")
        # The code was never received, so it still works with the right trust.
        self.assertEqual(pair_device(self.origin, code, "Laptop", self.certificate).origin, self.origin)
        with self.assertRaises(CredentialError):
            pair_device(self.origin.replace("https", "http"), code, "Laptop", self.certificate)

    def test_a_redirect_is_never_followed(self) -> None:
        followed = []

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                followed.append(self.path)
                self.send_response(307)
                self.send_header("Location", "https://evil.example/api/v1/devices/pair")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(self.certificate, self.key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(PairingFailed) as refused:
            pair_device(f"https://127.0.0.1:{server.server_address[1]}", "AAAA", "Laptop", self.certificate)
        self.assertEqual((refused.exception.code, followed), ("redirect_refused", ["/api/v1/devices/pair"]))

    def test_the_local_api_pairs_stores_and_never_answers_with_the_secret(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        store = FileStore(folder / "credential.json") if os.name == "posix" else CredentialStore()
        app = local_app(folder / "root", credentials=store, server_ca_file=self.certificate)
        body = json.dumps({"origin": self.origin, "code": self.pairing_code(), "name": "Desk"}).encode()
        headers = {**WRITE_HEADERS, "content-type": "application/json"}
        self.assertEqual(request(app, "POST", "/api/device-credential/pair", body=body,
                                 headers={"content-type": "application/json"})[0], 403)
        status, response, content = request(app, "POST", "/api/device-credential/pair", body=body, headers=headers)
        self.assertEqual(status, 200, content)
        answer = json.loads(content)
        self.assertEqual((answer["storage"], answer["credential"]["origin"]), (store.kind, self.origin))
        self.assertEqual(response["cache-control"], "no-store")
        secret = store.current().credential.split(".")[1]
        self.assertNotIn(secret, content.decode() + request(app, "GET", "/api/device-credential")[2].decode())
        untrusted = local_app(folder / "other", credentials=CredentialStore())
        status, _, content = request(untrusted, "POST", "/api/device-credential/pair", headers=headers, body=json.dumps(
            {"origin": self.origin, "code": self.pairing_code(), "name": "Desk"}).encode())
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (502, "server_certificate_untrusted"))
        status, _, content = request(app, "PUT", "/api/device-credential", headers=headers, body=json.dumps(document()).encode())
        self.assertEqual((status, json.loads(content)["credential"]["origin"]), (200, ORIGIN))
        if os.name == "posix":
            # Memory input does not replace the stored credential.
            self.assertNotEqual(FileStore(folder / "credential.json").current().origin, ORIGIN)
        status, _, content = request(app, "DELETE", "/api/device-credential", headers=WRITE_HEADERS)
        self.assertEqual((status, json.loads(content)["credential"]), (200, None))


class LocalProcessTest(unittest.TestCase):
    def run_local(self, root: Path, *arguments: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_local", "--data-root", str(root), *arguments],
            cwd=PYTHON, input=stdin, capture_output=True, text=True, timeout=60,
        )

    def test_a_missing_or_invalid_server_ca_file_stops_the_start(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / "not-a-certificate.pem").write_text("hello")
        for ca_file in (folder / "missing.pem", folder / "not-a-certificate.pem"):
            with self.subTest(ca_file=ca_file.name):
                result = self.run_local(folder / "root", "--server-ca-file", str(ca_file))
                self.assertEqual(result.returncode, 1)
                self.assertIn("is not a readable PEM certificate file", result.stderr)

    @unittest.skipUnless(os.name == "posix", "owner-only file checks are POSIX")
    def test_an_open_credential_file_stops_the_start(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        credential = folder / "credential.json"
        credential.write_text(json.dumps(document()))
        credential.chmod(0o644)
        result = self.run_local(folder / "root", "--device-credential-file", str(credential))
        self.assertEqual(result.returncode, 1)
        self.assertIn("readable by its owner only", result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)

    def test_the_desktop_handoff_reaches_the_running_backend_without_logging_the_secret(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        root = folder / "root"
        process = subprocess.Popen(
            [sys.executable, "-m", "inventory_local", "--data-root", str(root), "--desktop-control"],
            cwd=PYTHON, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            process.stdin.write(json.dumps({"type": "credential-storage", "persistent": True, "protected": True}) + "\n")
            process.stdin.write(json.dumps({"type": "device-credential", **document()}) + "\n")
            process.stdin.write("garbage " + SECRET + "\n")
            process.stdin.flush()
            with ThreadPoolExecutor(max_workers=1) as threads:
                ready = json.loads(threads.submit(process.stdout.readline).result(timeout=30))
                connection = http.client.HTTPConnection("127.0.0.1", ready["port"], timeout=10)
            connection.request("GET", "/api/device-credential", headers={"host": f"127.0.0.1:{ready['port']}"})
            status = json.load(connection.getresponse())
            connection.close()
            self.assertEqual(status, {"storage": "desktop", "persistent": True, "protected": True, "credential": {
                "origin": ORIGIN, "device_id": DEVICE, "account_id": None}})
        finally:
            process.stdin.close()
            process.wait(timeout=30)
            stderr = process.stderr.read()
            process.stdout.close()
            process.stderr.close()
        self.assertEqual(process.returncode, 0, stderr)
        log = "".join(path.read_text() for path in (root / "logs").glob("*.log"))
        self.assertIn("Desktop control message ignored", log)
        self.assertNotIn(SECRET, log + stderr)


if __name__ == "__main__":
    unittest.main()
