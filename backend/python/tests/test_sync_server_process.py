"""Two accounts on a real Sync server process with TLS and PostgreSQL, used by Local devices over HTTPS.

The rules themselves are covered in-process on both dialects; this test covers them together with the
process, the operator commands and the network, as an own server runs them.
"""

import unittest

from server_dialects import PostgresDatabase, requires_postgresql
from test_sync_client import HttpsDevice, HttpsServer

ACCOUNTS = ("home", "club")


@requires_postgresql
class PostgresServerProcessTest(HttpsServer, PostgresDatabase, unittest.TestCase):
    """Each account has a laptop, which published an inventory with an attachment, and a phone, which received it."""

    def setUp(self) -> None:
        super().setUp()
        self.command("account", "create", "club")
        self.laptops, self.phones, self.inventories = {}, {}, {}
        for account in ACCOUNTS:
            laptop = self.laptops[account] = HttpsDevice(self, "Laptop", account)
            inventory = laptop.call("POST", "/inventories", {"name": f"Tools of {account}"}, 201)["id"]
            name, files = (
                laptop.call("POST", f"/inventories/{inventory}/fields", {"name": kind, "field_type": kind}, 201)["id"]
                for kind in ("text", "attachment")
            )
            staged = laptop.upload(inventory, files, f"photo of {account}".encode())
            item = laptop.call("POST", f"/inventories/{inventory}/items", {"values": [
                {"field_id": name, "value": "Drill"}, {"field_id": files, "value": [staged]},
            ]}, 201)["id"]
            self.inventories[account] = (inventory, name, item)
            self.assertEqual(laptop.bind().outcome, "synchronized")
        for account in ACCOUNTS:
            phone = self.phones[account] = HttpsDevice(self, "Phone", account)
            result = phone.bind()
            self.assertEqual((result.outcome, result.downloaded), ("synchronized", 1))

    def edit(self, device: HttpsDevice, value: str) -> None:
        """Change the text of the account's row on ``device``."""
        inventory, field, item = self.inventories[device.account]
        device.save(inventory, item, {field: value})

    def text(self, device: HttpsDevice) -> str:
        inventory, field, item = self.inventories[device.account]
        return device.row(inventory, item)[1][field]

    def assert_holds_only_its_account(self, device: HttpsDevice, text: str) -> None:
        self.assertEqual([row["name"] for row in device.call("GET", "/inventories")], [f"Tools of {device.account}"])
        self.assertEqual(self.text(device), text)
        self.assertEqual(
            [path.read_bytes() for path in device.paths.attachments.glob("*.blob")], [f"photo of {device.account}".encode()],
        )

    def sync(self, *devices: HttpsDevice) -> None:
        for device in devices:
            result = device.run()
            self.assertEqual((result.outcome, result.code), ("synchronized", None), device.account)

    def test_each_account_syncs_only_its_own_data_also_after_a_restart(self) -> None:
        for account in ACCOUNTS:
            for device in (self.laptops[account], self.phones[account]):
                self.assert_holds_only_its_account(device, "Drill")
        self.stop()
        self.edit(self.laptops["home"], "Saw")
        self.assertEqual(self.laptops["home"].run().outcome, "interrupted")
        self.start()
        self.sync(self.laptops["home"], *self.phones.values(), self.laptops["club"])
        for account, text in (("home", "Saw"), ("club", "Drill")):
            for device in (self.laptops[account], self.phones[account]):
                self.assert_holds_only_its_account(device, text)

    def test_concurrent_changes_give_one_open_case_on_both_devices_of_the_account(self) -> None:
        laptop, phone = self.laptops["home"], self.phones["home"]
        self.edit(laptop, "Saw")
        self.edit(phone, "Axe")
        self.sync(laptop, phone, laptop, self.laptops["club"], self.phones["club"])
        self.assertEqual([(case["kind"], case["status"]) for case in laptop.cases()], [("content", "open")])
        self.assertEqual(phone.cases(), laptop.cases())
        self.assertEqual((self.text(laptop), self.text(phone)), ("Saw", "Saw"))
        self.assertEqual((self.laptops["club"].cases(), self.phones["club"].cases()), ([], []))

    def test_a_full_restore_brings_back_both_accounts_and_pauses_their_devices(self) -> None:
        self.command("backup", "create", "full")
        archive = next((self.root / "backups").iterdir())
        for account in ACCOUNTS:
            self.edit(self.laptops[account], "after the backup")
            self.sync(self.laptops[account], self.phones[account])
        self.stop()
        self.command("restore", "full", str(archive), "--confirm", "full")
        self.start()
        for account in ACCOUNTS:
            for device in (self.laptops[account], self.phones[account]):
                result = device.run()
                self.assertEqual((result.outcome, result.code), ("paused", "generation-changed"))
                # A paused device keeps what it has until its user compares.
                self.assert_holds_only_its_account(device, "after the backup")
            tablet = HttpsDevice(self, "Tablet", account)
            self.assertEqual(tablet.bind().outcome, "synchronized")
            self.assert_holds_only_its_account(tablet, "Drill")


if __name__ == "__main__":
    unittest.main()
