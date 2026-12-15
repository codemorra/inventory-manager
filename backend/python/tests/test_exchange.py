"""Verify v1 exchange without writing into the committed reference data."""

import hashlib
import shutil
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from inventory_local.database import connect
from inventory_local.attachments import ManagedOriginals
from inventory_local.exchange import inspect_archive
from inventory_local.restores import restore_fresh
from inventory_domain.errors import DomainError
from inventory_local.exports import write_inventory_archive
from inventory_local.sqlite import SqliteStore
from test_startup import FIXTURE, MIGRATIONS, fingerprint


class ExchangeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.fixture = FIXTURE.parent

    def test_backup_schema_and_original_survive_archive_round_trip(self) -> None:
        backup = restore_fresh(self.fixture / "backup.zip", self.root / "data", MIGRATIONS)
        database = self.root / "data" / "inventory.db"
        baseline = self.root / "reference.db"
        shutil.copyfile(FIXTURE, baseline)
        self.assertEqual(fingerprint(database), fingerprint(baseline))
        with closing(connect(database)) as db:
            inventory_id = db.execute("SELECT id FROM inventories").fetchone()[0]
            label_id = db.execute("SELECT id FROM inventory_fields WHERE name = 'Label'").fetchone()[0]
        digest = hashlib.sha256((self.fixture / "attachment.txt").read_bytes()).hexdigest()
        self.assertIn(digest, {file["sha256"] for file in backup["files"]})

        reference = inspect_archive(self.fixture / "inventory.zip")
        output = self.root / "export.zip"
        store = SqliteStore(database)
        originals = ManagedOriginals(self.root / "data" / "attachments", store)
        exported = write_inventory_archive(store, originals, inventory_id, output).manifest
        self.assertEqual(inspect_archive(output), exported)
        self.assertEqual(exported["inventory"], reference["inventory"])
        self.assertEqual(exported["attachments"][0]["sha256"], digest)
        label = next(field["key"] for field in exported["fields"] if field["name"] == "Label")
        self.assertEqual(
            [next(cell["value"] for cell in row["values"] if cell["field"] == label) for row in exported["items"]],
            ["Gerät A", "Gerät B"],
        )
        with ZipFile(output) as archive:
            self.assertEqual(archive.read("attachments/a1"), (self.fixture / "attachment.txt").read_bytes())

        with closing(connect(database)) as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM inventory_item_values WHERE field_id = ? AND value = ?",
                (label_id, '"Gerät A"'),
            ).fetchone())

    def test_corrupted_original_cannot_publish_restored_database(self) -> None:
        damaged = self.root / "damaged.zip"
        with ZipFile(self.fixture / "backup.zip") as original, ZipFile(damaged, "w") as archive:
            for name in original.namelist():
                contents = original.read(name)
                if name.startswith("attachments/"):
                    contents = bytes(len(contents))
                archive.writestr(name, contents)
        with self.assertRaises(DomainError) as raised:
            restore_fresh(damaged, self.root / "data", MIGRATIONS)
        self.assertEqual(raised.exception.code, "invalid_backup_archive")
        self.assertFalse((self.root / "data").exists())
