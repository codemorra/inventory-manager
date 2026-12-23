"""Server backups on SQLite and PostgreSQL: archive content and scope, verification, operating limits and
capture while the server writes."""

import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from sqlalchemy import Engine, insert, select

from inventory_domain.identity import new_id
from inventory_server import accounts, backups, devices
from inventory_server.cli import _release_backup_references
from inventory_server.database import head_revision, prepare_database, write_connection
from inventory_server.files import FileStore, add_reference, remove_references
from inventory_server.root import MaintenanceBusy, ServerPaths, hold_maintenance_lock
from inventory_server.schema import file_instances, file_references
from inventory_server.store import ObjectChange, account_transaction

from server_dialects import PYTHON, STAMP, PostgresDatabase, SqliteDatabase, requires_postgresql, serving


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def publish(engine: Engine, paths: ServerPaths, account: str, data: bytes, holder: str | None = None) -> str:
    """Store ``data`` as a published original of ``account``, held as attachment ``holder`` if given."""
    instance = new_id()
    folder = paths.originals / account / "files"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / instance).write_bytes(data)
    with write_connection(engine) as connection, connection.begin():
        connection.execute(insert(file_instances).values(
            account_id=account, id=instance, sha256=digest(data), byte_size=len(data), state="published", created_at=STAMP,
        ))
        if holder is not None:
            add_reference(connection, account, digest(data), "attachment", holder)
    return instance


def unhold(engine: Engine, account: str, holder: str) -> None:
    with write_connection(engine) as connection, connection.begin():
        remove_references(connection, account, "attachment", [holder])


def backup_references(engine: Engine) -> list:
    with engine.connect() as connection:
        return connection.execute(select(file_references).where(file_references.c.holder_kind == "backup")).all()


def members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def rows(content: dict[str, bytes], table: str) -> list[list]:
    return [json.loads(line) for line in content[f"tables/{table}.jsonl"].decode().splitlines()]


def rewrite(source: Path, target: Path, change) -> None:
    """Copy an archive member by member, letting ``change(name, data)`` return new data (or ``None`` to drop it)."""
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for name in old.namelist():
            data = change(name, old.read(name))
            if data is not None:
                new.writestr(name, data)


class BackupTests:
    """Backup rules of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home").id
        self.target = self.root / "backups"
        self.addCleanup(setattr, backups, "stage_hook", None)

    def create(self, kind: str = "full", account: str | None = None, **options) -> backups.CreatedBackup:
        return backups.create_backup(self.db, self.paths, self.target, kind, account, **options)

    def write(self, account: str, name: str) -> None:
        with account_transaction(self.db, account, 1) as transaction:
            transaction.publish([ObjectChange("group", {"kind": "group", "id": new_id(), "name": name})])

    def hook(self, stage: str, action) -> None:
        def run(name: str) -> None:
            if name == stage:
                action()
        backups.stage_hook = run

    def test_a_full_backup_holds_all_rows_and_originals_and_verifies(self) -> None:
        self.write(self.home, "tools")
        instance = publish(self.db, self.paths, self.home, b"photo", holder=new_id())
        publish(self.db, self.paths, self.home, b"only uploaded")  # held by nothing the archive keeps
        paired = devices.redeem(self.db, devices.create_pairing_code(self.db, self.home).code, "Phone")
        devices.create_pairing_code(self.db, self.home)
        created = self.create()
        self.assertTrue(backups.NAME.match(created.path.name))
        self.assertEqual((created.kind, created.accounts, created.originals), ("full", (self.home,), 1))
        self.assertEqual(os.stat(created.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o700)
        manifest = backups.verify_backup(created.path)
        self.assertEqual(
            (manifest["kind"], manifest["origin"], manifest["dialect"], manifest["schema_revision"]),
            ("full", "manual", self.dialect, head_revision()),
        )
        self.assertEqual(
            [(member["table"], member["columns"]) for member in manifest["members"] if "table" in member],
            [(table.name, [column.name for column in table.columns]) for table in backups.TABLES],
        )
        content = members(created.path)
        self.assertEqual(content[f"originals/{self.home}/{digest(b'photo')}"], b"photo")
        self.assertEqual([row[1] for row in rows(content, "file_instances")], [instance])
        self.assertEqual([row[0] for row in rows(content, "devices")], [paired.device.id])
        self.assertEqual(len(rows(content, "objects")), 1)
        self.assertNotIn("tables/pairing_codes.jsonl", content)
        self.assertNotIn("tables/file_uploads.jsonl", content)
        self.assertNotIn("tables/sync_devices.jsonl", content)
        self.assertEqual(backup_references(self.db), [])
        self.assertEqual([path.name for path in self.target.iterdir()], [created.path.name])
        listed = backups.list_backups(self.target)
        self.assertEqual([(item.path, item.manifest["kind"]) for item in listed], [(created.path, "full")])

    def test_damaged_or_incompatible_archives_are_refused_with_the_first_failing_member(self) -> None:
        publish(self.db, self.paths, self.home, b"photo", holder=new_id())
        created = self.create()
        original = f"originals/{self.home}/{digest(b'photo')}"
        truncated = self.root / "truncated.zip"
        truncated.write_bytes(created.path.read_bytes()[:-200])
        with self.assertRaisesRegex(backups.BackupError, "truncated"):
            backups.verify_backup(truncated)
        altered = self.root / "altered.zip"
        rewrite(created.path, altered, lambda name, data: b"photX" if name == original else data)
        with self.assertRaisesRegex(backups.BackupError, f"Member {original}: content does not match"):
            backups.verify_backup(altered)
        flipped = bytearray(created.path.read_bytes())
        flipped[flipped.index(b"photo")] ^= 1
        bit = self.root / "bit.zip"
        bit.write_bytes(bytes(flipped))
        with self.assertRaisesRegex(backups.BackupError, f"Member {original}: damaged"):
            backups.verify_backup(bit)

        def manifest_change(change):
            def run(name: str, data: bytes) -> bytes:
                if name != backups.MANIFEST:
                    return data
                manifest = json.loads(data)
                change(manifest)
                return json.dumps(manifest).encode()
            return run

        newer = self.root / "newer.zip"
        rewrite(created.path, newer, manifest_change(lambda m: m.update(schema_revision="9999")))
        with self.assertRaisesRegex(backups.BackupError, "manifest.json: newer or unknown schema revision"):
            backups.verify_backup(newer)
        miscounted = self.root / "miscounted.zip"
        rewrite(created.path, miscounted, manifest_change(
            lambda m: next(x for x in m["members"] if x.get("table") == "objects").update(rows=3)
        ))
        with self.assertRaisesRegex(backups.BackupError, "Member tables/objects.jsonl: row count"):
            backups.verify_backup(miscounted)
        missing = self.root / "missing.zip"
        rewrite(created.path, missing, lambda name, data: None if name == original else data)
        with self.assertRaisesRegex(backups.BackupError, f"Member {original}: member list"):
            backups.verify_backup(missing)
        foreign = self.root / "foreign.zip"
        line = json.dumps([new_id(), STAMP]).encode() + b"\n"
        with zipfile.ZipFile(created.path) as old, zipfile.ZipFile(foreign, "w") as new:
            manifest = json.loads(old.read(backups.MANIFEST))
            for member in manifest["members"]:
                data = old.read(member["path"])
                if member["path"] == "tables/accounts.jsonl":
                    data += line
                    member.update(bytes=len(data), sha256=digest(data), rows=member["rows"] + 1)
                new.writestr(member["path"], data)
            new.writestr(backups.MANIFEST, json.dumps(manifest))
        with self.assertRaisesRegex(backups.BackupError, "Member tables/accounts.jsonl: damaged \\(row of an account outside"):
            backups.verify_backup(foreign)
        self.assertEqual(
            [item.manifest is None for item in backups.list_backups(self.target)], [False],
        )
        (self.target / created.path.name.replace("-full-", "-account-")).write_bytes(truncated.read_bytes())
        self.assertEqual(sorted(item.manifest is None for item in backups.list_backups(self.target)), [False, True])

    def test_too_little_space_or_a_full_disk_leave_no_archive_and_no_reference(self) -> None:
        publish(self.db, self.paths, self.home, b"photo" * 1000, holder=new_id())
        with mock.patch.object(backups, "_free_bytes", return_value=10**6):
            with self.assertRaisesRegex(backups.BackupError, "too little free space"):
                self.create(free_space_reserve=10**6)
        self.assertEqual(backup_references(self.db), [])
        original = backups._Member.write

        def full(member, data: bytes) -> None:
            if len(data) == 5000:
                raise OSError(errno.ENOSPC, "No space left on device")
            original(member, data)

        with mock.patch.object(backups._Member, "write", full):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(backup_references(self.db), [])

    def test_a_crash_during_capture_leaves_only_a_partial_file_and_references_the_next_run_removes(self) -> None:
        publish(self.db, self.paths, self.home, b"photo", holder=new_id())
        script = (
            "import os, sys\nfrom pathlib import Path\n"
            "from inventory_server import backups\nfrom inventory_server.database import create_database_engine\n"
            "from inventory_server.root import ServerPaths\n"
            "backups.stage_hook = lambda stage: os._exit(9) if stage == 'copied' else None\n"
            "paths = ServerPaths(Path(sys.argv[1]))\n"
            "from inventory_server.configuration import parse_database_url\n"
            "url = os.environ.get('INVENTORY_DATABASE_URL')\n"
            "engine = create_database_engine(paths, parse_database_url(url) if url else None)\n"
            "backups.create_backup(engine, paths, Path(sys.argv[2]), 'full')\n"
        )
        environment = {**os.environ, **self.environment()}
        crashed = subprocess.run(
            [sys.executable, "-c", script, str(self.root), str(self.target)], cwd=PYTHON, env=environment, timeout=60,
        )
        self.assertEqual(crashed.returncode, 9)
        left = list(self.target.iterdir())
        self.assertEqual(len(left), 1)
        self.assertTrue(left[0].name.endswith(".partial"))
        self.assertEqual(backups.list_backups(self.target), [])
        self.assertEqual(len(backup_references(self.db)), 1)
        # The server start drops the references while no backup runs, but not while one does.
        with hold_maintenance_lock(self.paths, "backup"):
            _release_backup_references(self.db, self.paths)
        self.assertEqual(len(backup_references(self.db)), 1)
        _release_backup_references(self.db, self.paths)
        self.assertEqual(backup_references(self.db), [])
        created = self.create()
        self.assertEqual(list(self.target.iterdir()), [created.path])

    def test_originals_referenced_by_the_snapshot_are_held_until_copied(self) -> None:
        files = FileStore(self.db, self.paths, 0)
        early = new_id()
        publish(self.db, self.paths, self.home, b"early", holder=early)
        late: list[str] = []

        def publish_late() -> None:
            late.append(publish(self.db, self.paths, self.home, b"late", holder=new_id()))

        def release_early() -> None:
            unhold(self.db, self.home, early)
            files.cleanup()

        self.hook("held", publish_late)
        stages = backups.stage_hook
        backups.stage_hook = lambda stage: (stages(stage), release_early() if stage == "captured" else None)
        created = self.create()
        content = members(created.path)
        self.assertEqual(content[f"originals/{self.home}/{digest(b'early')}"], b"early")
        self.assertEqual(content[f"originals/{self.home}/{digest(b'late')}"], b"late")
        backups.verify_backup(created.path)
        files.cleanup()
        with self.db.connect() as connection:
            kept = connection.execute(select(file_instances.c.sha256)).scalars().all()
        self.assertEqual(kept, [digest(b"late")])

    def test_an_original_released_between_snapshot_and_hold_fails_the_run_cleanly(self) -> None:
        files = FileStore(self.db, self.paths, 0)
        holder = new_id()
        self.hook("held", lambda: publish(self.db, self.paths, self.home, b"late", holder=holder))
        stages = backups.stage_hook

        def release() -> None:
            unhold(self.db, self.home, holder)
            files.cleanup()

        backups.stage_hook = lambda stage: (stages(stage), release() if stage == "captured" else None)
        with self.assertRaisesRegex(backups.BackupError, "run the backup again"):
            self.create()
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(backup_references(self.db), [])
        backups.stage_hook = None
        backups.verify_backup(self.create().path)

    def test_a_backup_during_concurrent_writes_and_cleanup_is_consistent(self) -> None:
        files = FileStore(self.db, self.paths, 0)
        stop = threading.Event()
        failures: list[BaseException] = []

        def writer() -> None:
            count = 0
            try:
                while not stop.is_set():
                    count += 1
                    self.write(self.home, f"g{count}")
                    holder = new_id()
                    publish(self.db, self.paths, self.home, f"file {count}".encode(), holder=holder)
                    if count % 2:
                        unhold(self.db, self.home, holder)
                    files.cleanup()
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            created = []
            for _ in range(5):
                try:
                    created.append(self.create())
                except backups.BackupError as error:
                    self.assertIn("run the backup again", str(error))
        finally:
            stop.set()
            thread.join()
        self.assertEqual(failures, [])
        self.assertTrue(created)
        for item in created:
            backups.verify_backup(item.path)
            content = members(item.path)
            data = rows(content, "account_data")[0]
            feed = rows(content, "feed_entries")
            self.assertEqual(data[3], max((entry[2] for entry in feed), default=0))
            self.assertEqual(len(rows(content, "objects")), data[3])
            instances = {row[1]: row[2] for row in rows(content, "file_instances")}
            referenced = {row[1] for row in rows(content, "file_references")}
            self.assertEqual(set(instances), referenced)
            for sha256 in instances.values():
                self.assertEqual(digest(content[f"originals/{self.home}/{sha256}"]), sha256)
        self.assertEqual(backup_references(self.db), [])

    def test_the_maintenance_lock_orders_commands_backups_and_restores(self) -> None:
        with hold_maintenance_lock(self.paths, "backup"):
            with hold_maintenance_lock(self.paths, "command"), hold_maintenance_lock(self.paths, "command"):
                pass
            with self.assertRaisesRegex(MaintenanceBusy, "Another backup"):
                with hold_maintenance_lock(self.paths, "backup"):
                    pass
            with self.assertRaisesRegex(MaintenanceBusy, "operator command, backup or restore"):
                with hold_maintenance_lock(self.paths, "restore"):
                    pass
        with hold_maintenance_lock(self.paths, "restore"):
            for mode in ("command", "backup"):
                with self.assertRaises(MaintenanceBusy):
                    with hold_maintenance_lock(self.paths, mode):
                        pass
            refused = self.command("account", "list")
            self.assertEqual(refused.returncode, 1)
            self.assertIn("A restore is running", refused.stderr)
        self.assertEqual(self.command("account", "list").returncode, 0)

    def command(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env={**os.environ, **self.environment()},
        )

    def test_backup_commands_run_against_the_running_server(self) -> None:
        publish(self.db, self.paths, self.home, b"photo", holder=new_id())
        other = self.root / "elsewhere"
        with serving("sync", self.root, self.environment()):
            full = self.command("backup", "create", "full")
            self.assertEqual(full.returncode, 0, full.stderr)
            self.assertIn("Created full backup", full.stdout)
            single = self.command("backup", "create", "account", "home", "--directory", str(other))
            self.assertEqual(single.returncode, 0, single.stderr)
            self.assertIn("(accounts: 1, originals: 1,", single.stdout)
        listed = self.command("backup", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        lines = listed.stdout.splitlines()
        self.assertEqual(lines[0], "file\tkind\torigin\taccounts\tcreated\tbytes\tstate")
        self.assertEqual([line.split("\t")[1:4] + line.split("\t")[6:] for line in lines[1:]],
                         [["full", "manual", self.home, "complete"]])
        moved = self.command("--backup-directory", str(other), "backup", "list")
        self.assertIn("\taccount\tmanual\t", moved.stdout)
        archive = next(other.iterdir())
        verified = subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "backup", "verify", str(archive)],
            cwd=PYTHON, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn("account backup (manual) of 1 account(s)", verified.stdout)
        archive.write_bytes(archive.read_bytes()[:100])
        damaged = subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "backup", "verify", str(archive)],
            cwd=PYTHON, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(damaged.returncode, 1)
        self.assertIn("Refused: The file is not a complete backup archive", damaged.stderr)
        self.assertEqual(self.command("backup", "create", "account", "nobody").returncode, 1)
        self.assertEqual(self.command("backup", "create", "full", "home").returncode, 2)


class SqliteBackupTests(BackupTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresBackupTests(BackupTests, PostgresDatabase, unittest.TestCase):
    def test_an_account_backup_holds_only_that_accounts_rows_and_originals(self) -> None:
        other = accounts.create_account(self.db, "other").id
        for account, name in ((self.home, b"home"), (other, b"other")):
            self.write(account, name.decode())
            publish(self.db, self.paths, account, name, holder=new_id())
            devices.redeem(self.db, devices.create_pairing_code(self.db, account).code, "Phone")
        created = self.create("account", other)
        self.assertEqual(created.accounts, (other,))
        content = members(created.path)
        self.assertNotIn("tables/devices.jsonl", content)
        self.assertNotIn("tables/server_identity.jsonl", content)
        self.assertEqual(
            sorted(name for name in content if name.startswith("originals/")), [f"originals/{other}/{digest(b'other')}"],
        )
        manifest = backups.verify_backup(created.path)
        for member in manifest["members"]:
            if "table" in member and "account_id" in member["columns"]:
                index = member["columns"].index("account_id")
                self.assertEqual({row[index] for row in rows(content, member["table"])} - {other}, set())
        self.assertEqual(rows(content, "accounts")[0][0], other)
        full = members(self.create().path)
        self.assertEqual(sorted(row[0] for row in rows(full, "accounts")), sorted((self.home, other)))
        self.assertEqual(len(rows(full, "devices")), 2)


if __name__ == "__main__":
    unittest.main()
