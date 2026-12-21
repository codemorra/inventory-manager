"""Paired devices of the Sync server on SQLite and PostgreSQL."""

import http.client
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest import mock

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from inventory_server import accounts, devices
from inventory_server.api import DEVICE_FAILURES_PER_ADDRESS, PAIRING_FAILURES_PER_ADDRESS, Access
from inventory_server.app import create_app
from inventory_server.database import prepare_database
from inventory_server.devices import DeviceRevoked
from inventory_server.schema import devices as device_table
from inventory_server.store import ObjectChange, account_transaction

from asgi import request
from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, new_id, requires_postgresql, serving


class DeviceTests:
    """Device rules of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home")
        self.app = create_app("sync", (), Access(self.db))

    def call(self, method: str, path: str, body: object = None, bearer: str | None = None,
             address: str = "203.0.113.1") -> tuple[int, object]:
        headers = {"content-type": "application/json"} if body is not None else {}
        if bearer:
            headers["authorization"] = f"Bearer {bearer}"
        status, _, content = request(
            self.app, method, path, headers=headers, body=json.dumps(body).encode() if body is not None else None, client=address,
        )
        return status, json.loads(content) if content else None

    def pair(self, name: str = "Laptop", account_id: str | None = None) -> dict:
        code = devices.create_pairing_code(self.db, account_id or self.home.id)
        status, paired = self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": name})
        self.assertEqual(status, 200)
        return paired

    def test_a_pairing_code_pairs_one_device_whose_credential_is_stored_as_check_value(self) -> None:
        code = devices.create_pairing_code(self.db, self.home.id)
        self.assertRegex(code.code, r"^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")
        status, paired = self.call("POST", "/api/v1/devices/pair", {"code": code.code.lower(), "name": "Laptop"})
        self.assertEqual(status, 200)
        device_id, secret = paired["credential"].split(".")
        self.assertEqual((paired["device"]["id"], paired["device"]["name"], paired["account_id"]), (device_id, "Laptop", self.home.id))
        self.assertGreaterEqual(len(secret), 43)
        status, body = self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": "Other"})
        self.assertEqual((status, body["detail"]["code"]), (403, "pairing_code_invalid"))
        with self.db.connect() as connection:
            dump = repr([tuple(row) for table in ("devices", "pairing_codes")
                         for row in connection.execute(text(f"SELECT * FROM {table}"))])
        for value in (secret, code.code, code.code.replace("-", "")):
            self.assertNotIn(value, dump)
        status, me = self.call("GET", "/api/v1/device", bearer=paired["credential"])
        self.assertEqual((status, me["device"]["id"], me["account_id"]), (200, device_id, self.home.id))

    def test_expired_codes_locked_accounts_and_bad_names_pair_nothing(self) -> None:
        code = devices.create_pairing_code(self.db, self.home.id)
        status, body = self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": " padded"})
        self.assertEqual((status, body["detail"]["code"]), (422, "invalid_device_name"))
        status, body = self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": 7})
        self.assertEqual((status, body["detail"]["code"]), (422, "invalid_request"))
        start = devices._now()
        with mock.patch.object(devices, "_now", return_value=start + devices.PAIRING_LIFETIME):
            self.assertIsNone(devices.redeem(self.db, code.code, "Late"))
        self.assertIsNone(devices.redeem(self.db, code.code, "Late"))
        code = devices.create_pairing_code(self.db, self.home.id)
        accounts.lock_account(self.db, self.home.id)
        self.assertIsNone(devices.redeem(self.db, code.code, "Locked"))
        self.assertEqual(devices.list_devices(self.db, self.home.id), [])

    def test_concurrent_redemptions_of_one_code_pair_exactly_one_device(self) -> None:
        code = devices.create_pairing_code(self.db, self.home.id)
        engines = [self.engine() for _ in range(4)]
        barrier = Barrier(len(engines))

        def redeem(index: int):
            barrier.wait()
            return devices.redeem(engines[index], code.code, f"Device {index}")

        with ThreadPoolExecutor(len(engines)) as threads:
            results = list(threads.map(redeem, range(len(engines))))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(len(devices.list_devices(self.db, self.home.id)), 1)

    def test_only_a_valid_bearer_reaches_the_device_routes(self) -> None:
        credential = self.pair()["credential"]
        for method, path in (("GET", "/api/v1/device"), ("POST", "/api/v1/device/rotate")):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path)[0], 401)
        device_id = credential.split(".")[0]
        for broken in ("", "x", f"{device_id}.", f"{device_id}.{'A' * 43}", f"{new_id()}.{credential.split('.')[1]}",
                       credential + "x", credential.upper()):
            with self.subTest(broken=broken):
                self.assertEqual(self.call("GET", "/api/v1/device", bearer=broken)[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=credential)[0], 200)

    def test_rotation_keeps_the_old_secret_until_the_new_one_is_used(self) -> None:
        old = self.pair()["credential"]
        status, lost = self.call("POST", "/api/v1/device/rotate", bearer=old)
        self.assertEqual(status, 200)
        # The response was lost: the old secret still works and the device rotates again.
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=old)[0], 200)
        _, rotated = self.call("POST", "/api/v1/device/rotate", bearer=old)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=lost["credential"])[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=rotated["credential"])[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=old)[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=rotated["credential"])[0], 200)

    def test_revocation_and_lock_stop_a_device_and_unlock_restores_it(self) -> None:
        laptop, phone = self.pair("Laptop"), self.pair("Phone")
        self.call("POST", "/api/v1/device/rotate", bearer=laptop["credential"])
        devices.revoke(self.db, self.home.id, laptop["device"]["id"])
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=laptop["credential"])[0], 401)
        with self.db.connect() as connection:
            self.assertIsNone(connection.execute(
                select(device_table.c.pending_secret_hash).where(device_table.c.id == laptop["device"]["id"])
            ).scalar_one())
        listed = devices.list_devices(self.db, self.home.id)
        self.assertEqual([(item.name, item.revoked_at is not None) for item in listed], [("Laptop", True), ("Phone", False)])
        with self.assertRaises(accounts.AccountError):
            devices.revoke(self.db, self.home.id, new_id())
        accounts.lock_account(self.db, self.home.id)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=phone["credential"])[0], 401)
        accounts.unlock_account(self.db, self.home.id)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=phone["credential"])[0], 200)

    def test_a_revocation_or_lock_after_authentication_refuses_the_write(self) -> None:
        paired = self.pair()
        for name, stop, restart in (
            ("revoked", lambda: devices.revoke(self.db, self.home.id, device.id), None),
            ("locked", lambda: accounts.lock_account(self.db, self.home.id), lambda: accounts.unlock_account(self.db, self.home.id)),
        ):
            with self.subTest(name):
                if name == "locked":
                    paired = self.pair()
                device = devices.authenticate(self.db, f"Bearer {paired['credential']}")
                self.assertIsNotNone(device)
                stop()
                with self.assertRaises(DeviceRevoked):
                    with account_transaction(self.db, self.home.id, 1) as transaction:
                        devices.require_device(transaction.connection, self.home.id, device.id)
                        transaction.publish([ObjectChange("group", {"kind": "group", "id": new_id(), "name": "g"})])
                with self.db.connect() as connection:
                    self.assertEqual(connection.execute(text("SELECT count(*) FROM objects")).scalar_one(), 0)
                if restart:
                    restart()
        device = devices.authenticate(self.db, f"Bearer {paired['credential']}")
        with account_transaction(self.db, self.home.id, 1) as transaction:
            devices.require_device(transaction.connection, self.home.id, device.id)
            transaction.publish([ObjectChange("group", {"kind": "group", "id": new_id(), "name": "g"})])

    def test_failed_pairings_and_device_logins_are_limited_per_address(self) -> None:
        for _ in range(PAIRING_FAILURES_PER_ADDRESS):
            self.assertEqual(self.call("POST", "/api/v1/devices/pair", {"code": "AAAA-AAAA-AAAA-AAAA", "name": "x"},
                                       address="198.51.100.1")[0], 403)
        code = devices.create_pairing_code(self.db, self.home.id)
        status, body = self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": "x"}, address="198.51.100.1")
        self.assertEqual((status, body["detail"]["code"]), (429, "too_many_attempts"))
        self.assertEqual(self.call("POST", "/api/v1/devices/pair", {"code": code.code, "name": "x"},
                                   address="198.51.100.2")[0], 200)
        for _ in range(DEVICE_FAILURES_PER_ADDRESS):
            self.call("GET", "/api/v1/device", bearer=f"{new_id()}.{'A' * 43}", address="198.51.100.3")
        self.assertEqual(self.call("GET", "/api/v1/device", bearer="anything", address="198.51.100.3")[0], 429)

    def test_logs_name_devices_but_never_credentials(self) -> None:
        with self.assertLogs("inventory_server", "INFO") as logged:
            paired = self.pair()
            _, rotated = self.call("POST", "/api/v1/device/rotate", bearer=paired["credential"])
        self.assertEqual([record.getMessage() for record in logged.records], ["Device paired", "Device secret rotated"])
        dump = repr([record.__dict__ for record in logged.records])
        self.assertIn(paired["device"]["id"], dump)
        for credential in (paired["credential"], rotated["credential"]):
            self.assertNotIn(credential.split(".")[1], dump)

    def test_operator_commands_pair_list_and_revoke_devices_of_a_running_server(self) -> None:
        environment = {**os.environ, **self.environment()}

        def command(*arguments: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
                cwd=PYTHON, capture_output=True, text=True, timeout=60, env=environment,
            )

        def call(port: int, method: str, path: str, body: dict | None = None, bearer: str | None = None):
            headers = {"content-type": "application/json"}
            if bearer:
                headers["authorization"] = f"Bearer {bearer}"
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as client:
                client.request(method, path, json.dumps(body) if body is not None else None, headers)
                response = client.getresponse()
                return response.status, json.load(response)

        with serving("sync", self.root, self.environment()) as readiness:
            port = readiness["port"]
            created = command("pairing-code", "create", "home")
            self.assertEqual(created.returncode, 0, created.stderr)
            code = created.stdout.split(": ", 1)[1].split(" ")[0]
            status, paired = call(port, "POST", "/api/v1/devices/pair", {"code": code, "name": "Desktop"})
            self.assertEqual(status, 200)
            credential, device_id = paired["credential"], paired["device"]["id"]
            self.assertEqual(call(port, "GET", "/api/v1/device", bearer=credential)[0], 200)
            listed = command("device", "list", "home")
            self.assertEqual(listed.returncode, 0)
            self.assertEqual(listed.stdout.splitlines()[1].split("\t")[:2], [device_id, "Desktop"])
            with self.db.connect() as connection:
                stored = connection.execute(select(device_table.c.secret_hash)).scalar_one()
            self.assertNotIn(stored, listed.stdout)
            self.assertNotIn(credential.split(".")[1], listed.stdout + created.stderr)
            self.assertEqual(command("device", "revoke", "home", new_id()).returncode, 1)
            revoked = command("device", "revoke", "home", device_id)
            self.assertEqual(revoked.returncode, 0, revoked.stderr)
            self.assertEqual(call(port, "GET", "/api/v1/device", bearer=credential)[0], 401)
        log = "".join(path.read_text() for path in (self.root / "logs").glob("*.log"))
        self.assertIn("Device paired", log)
        self.assertNotIn(credential.split(".")[1], log)


class SqliteDeviceTests(DeviceTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresDeviceTests(DeviceTests, PostgresDatabase, unittest.TestCase):
    def test_no_account_reaches_another_accounts_devices(self) -> None:
        other = accounts.create_account(self.db, "other")
        home_device = self.pair()
        other_device = self.pair(account_id=other.id)
        self.assertEqual([item.id for item in devices.list_devices(self.db, other.id)], [other_device["device"]["id"]])
        with self.assertRaises(accounts.AccountError):
            devices.revoke(self.db, other.id, home_device["device"]["id"])
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=other_device["credential"])[1]["account_id"], other.id)
        device = devices.authenticate(self.db, f"Bearer {other_device['credential']}")
        with self.assertRaises(DeviceRevoked):
            with account_transaction(self.db, self.home.id, 1) as transaction:
                devices.require_device(transaction.connection, self.home.id, device.id)
        accounts.delete_account(self.db, other.id, "other")
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=other_device["credential"])[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/device", bearer=home_device["credential"])[0], 200)

    def test_a_revocation_waits_for_a_write_that_already_checked_the_device(self) -> None:
        paired = self.pair()
        device = devices.authenticate(self.db, f"Bearer {paired['credential']}")
        other = self.engine()
        with account_transaction(self.db, self.home.id, 1) as transaction:
            devices.require_device(transaction.connection, self.home.id, device.id)
            with other.connect() as connection, connection.begin():
                connection.execute(text("SET LOCAL lock_timeout = '200ms'"))
                with self.assertRaises(OperationalError):
                    connection.execute(text("UPDATE devices SET revoked_at = 'x' WHERE id = :d"), {"d": device.id})
            transaction.publish([ObjectChange("group", {"kind": "group", "id": new_id(), "name": "g"})])
        devices.revoke(other, self.home.id, device.id)
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {paired['credential']}"))


if __name__ == "__main__":
    unittest.main()
