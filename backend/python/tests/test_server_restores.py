"""Server restores on SQLite and PostgreSQL: full and account restore, credentials, generations, refusals
and crashes at every stage."""

import io
import json
import os
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

from sqlalchemy import Engine, select, text

from inventory_domain.identity import new_id
from inventory_server import accounts, backups, devices, files, restores, sync_service
from inventory_server.configuration import ServerConfiguration
from inventory_server.database import head_revision, prepare_database, write_connection
from inventory_server.files import FileStore
from inventory_server.root import hold_maintenance_lock
from inventory_server.schema import metadata
from inventory_server.store import ObjectChange, account_transaction

from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, requires_postgresql, serving
from test_server_backups import digest, publish, rewrite, unhold

HELLO = {"contract": 1, "contracts": [1], "capabilities": [], "requires": []}
# Rows a restore replaces by design and the tests compare separately.
VOLATILE = {"account_data", "feed_entries", "devices", "pairing_codes", "sync_devices", "sync_receipts", "file_uploads"}


def table_rows(engine: Engine, account: str | None = None) -> dict[str, list[tuple]]:
    """Every row of every server table (of one account if given), sorted."""
    with engine.connect() as connection:
        result = {}
        for table in metadata.sorted_tables:
            query = select(table)
            if account is not None:
                if "account_id" not in table.c and table.name != "accounts":
                    continue
                query = query.where((table.c.account_id if "account_id" in table.c else table.c.id) == account)
            result[table.name] = sorted(tuple(row) for row in connection.execute(query))
        return result


def archive_rows(path: Path) -> dict[str, list[tuple]]:
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read(backups.MANIFEST))
        return {
            member["table"]: sorted(tuple(json.loads(line)) for line in archive.read(member["path"]).decode().splitlines())
            for member in manifest["members"] if "table" in member
        }


def tree(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


class RestoreTests:
    """Restore rules of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home").id
        self.addCleanup(setattr, restores, "stage_hook", None)

    def configuration(self) -> ServerConfiguration:
        url = self.url() if self.dialect == "postgresql" else None
        return ServerConfiguration(self.root, url, "127.0.0.1", 0, "INFO", free_space_reserve=0)

    def restore(self, kind: str, path: Path, confirm: str | None = None, account: str | None = None) -> restores.Restored:
        self.db.dispose()
        output = io.StringIO()
        confirm = confirm if confirm is not None else ("full" if kind == "full" else account)
        result = restores.restore(self.configuration(), kind, path, confirm, output, account)
        self.output = output.getvalue()
        return result

    def backup(self, kind: str = "full", account: str | None = None) -> Path:
        return backups.create_backup(self.db, self.paths, self.root / "backups", kind, account).path

    def write(self, account: str, name: str, generation: int = 1) -> None:
        with account_transaction(self.db, account, generation) as transaction:
            transaction.publish([ObjectChange("group", {"kind": "group", "id": new_id(), "name": name})])

    def pair(self, account: str, name: str = "Phone") -> devices.Paired:
        return devices.redeem(self.db, devices.create_pairing_code(self.db, account).code, name)

    def generation(self, account: str) -> int:
        with self.db.connect() as connection:
            return connection.execute(
                text("SELECT generation FROM account_data WHERE account_id = :a"), {"a": account}
            ).scalar_one()

    def command(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=120, env={**os.environ, **self.environment()},
        )

    def drop_database(self) -> None:
        """Make the current database missing."""
        self.db.dispose()
        if self.dialect == "sqlite":
            for suffix in ("", "-wal", "-shm"):
                Path(str(self.paths.database) + suffix).unlink(missing_ok=True)
        else:
            with self.db.connect() as connection, connection.begin():
                for table in [*reversed(metadata.sorted_tables)]:
                    connection.execute(text(f'DROP TABLE "{table.name}" CASCADE'))
                connection.execute(text("DROP TABLE alembic_version"))

    def test_a_full_restore_activates_the_archive_with_a_new_generation_and_the_current_credentials(self) -> None:
        self.write(self.home, "tools")
        publish(self.db, self.paths, self.home, b"kept", holder=new_id())
        old = self.pair(self.home, "Old")
        devices.create_pairing_code(self.db, self.home)
        archive = self.backup()
        expected = archive_rows(archive)
        # Changes after the backup: the restore drops them except the credentials.
        self.write(self.home, "later")
        publish(self.db, self.paths, self.home, b"later", holder=new_id())
        devices.revoke(self.db, self.home, old.device.id)
        new = self.pair(self.home, "New")
        devices.create_pairing_code(self.db, self.home)
        current_devices = table_rows(self.db)["devices"]
        with account_transaction(self.db, self.home, 1) as transaction:
            sync_service.register_device(transaction.connection, self.home, new.device.id, 1)
        restored = self.restore("full", archive)
        self.assertEqual((restored.accounts, restored.suspended), ({self.home: 2}, 0))
        self.assertIn("Point of no return", self.output)
        self.assertEqual(backups.verify_backup(restored.pre_restore)["origin"], "pre-restore")
        rows = table_rows(self.db)
        for table, content in expected.items():
            if table not in VOLATILE:
                self.assertEqual(rows[table], content, table)
        self.assertEqual(rows["feed_entries"], [])
        self.assertEqual(rows["pairing_codes"], [])
        self.assertEqual(rows["sync_devices"], [])
        self.assertEqual(rows["devices"], current_devices)
        self.assertEqual([row[2:] for row in rows["account_data"]], [(2, 0, 0)])
        self.assertEqual(rows["account_data"][0][1], expected["account_data"][0][1])
        self.assertEqual(self.paths.originals.joinpath(self.home, "files", rows["file_instances"][0][1]).read_bytes(), b"kept")
        # The old device stays revoked, the current one keeps its credential and must read a new snapshot.
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {old.credential}"))
        device = devices.authenticate(self.db, f"Bearer {new.credential}")
        data_id = rows["account_data"][0][1]
        answer = sync_service.hello(self.db, device, {**HELLO, "account_data": {"id": data_id, "generation": 1}})
        self.assertEqual((answer.error, answer.members["generation"]), ("generation-changed", 2))
        FileStore(self.db, self.paths, 0).cleanup()
        self.assertEqual(sorted(tree(self.paths.originals / self.home).values()), [b"kept"])

    def test_without_a_current_database_devices_are_restored_suspended_until_resumed(self) -> None:
        kept = self.pair(self.home, "Kept")
        revoked = self.pair(self.home, "Revoked")
        devices.revoke(self.db, self.home, revoked.device.id)
        archive = self.backup()
        old_data_id = archive_rows(archive)["account_data"][0][1]
        self.drop_database()
        restored = self.restore("full", archive)
        self.assertEqual((restored.accounts, restored.suspended, restored.pre_restore), ({self.home: 2}, 1, None))
        self.assertIn("No current database", self.output)
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {kept.credential}"))
        listed = self.command("device", "list", "home")
        self.assertEqual(listed.stdout.splitlines()[0].split("\t")[-1], "suspended")
        states = {line.split("\t")[1]: line.split("\t")[4:] for line in listed.stdout.splitlines()[1:]}
        self.assertNotEqual(states["Kept"][1], "-")
        self.assertEqual(states["Revoked"][1], "-")
        self.assertNotEqual(states["Revoked"][0], "-")
        resumed = self.command("device", "resume", "home", kept.device.id)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        device = devices.authenticate(self.db, f"Bearer {kept.credential}")
        self.assertIsNotNone(device)
        # The generations devices hold are unknown: new account data, so the device rebinds.
        answer = sync_service.hello(self.db, device, {**HELLO, "account_data": {"id": old_data_id, "generation": 2}})
        self.assertEqual(answer.error, "foreign-account-data")
        self.assertNotEqual(table_rows(self.db)["account_data"][0][1], old_data_id)
        self.assertIn("device_not_suspended", self.command("device", "resume", "home", kept.device.id).stderr)
        self.assertIn("device_revoked", self.command("device", "resume", "home", revoked.device.id).stderr)
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {revoked.credential}"))

    def test_a_database_of_another_server_counts_as_no_current_credentials(self) -> None:
        paired = self.pair(self.home)
        archive = self.backup()
        self.drop_database()
        self.db = self.engine()
        prepare_database(self.db)
        stranger = accounts.bootstrap(self.db, "stranger").id
        restored = self.restore("full", archive)
        self.assertEqual((restored.accounts, restored.suspended), ({self.home: 2}, 1))
        self.assertEqual(backups.verify_backup(restored.pre_restore)["accounts"], [stranger])
        self.assertEqual([row[0] for row in table_rows(self.db)["accounts"]], [self.home])
        self.assertNotEqual(table_rows(self.db)["account_data"][0][1], archive_rows(archive)["account_data"][0][1])
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {paired.credential}"))

    def test_refused_restores_keep_the_current_state(self) -> None:
        self.write(self.home, "tools")
        archive = self.backup()
        self.write(self.home, "later")
        with serving("sync", self.root, self.environment()):
            refused = self.command("restore", "full", str(archive), "--confirm", "full")
            self.assertEqual(refused.returncode, 1)
            self.assertIn("The server is running on this data root", refused.stderr)
        before = table_rows(self.db)
        single = self.backup("account", self.home)

        def manifest_change(change):
            def run(name: str, data: bytes) -> bytes:
                if name != backups.MANIFEST:
                    return data
                manifest = json.loads(data)
                change(manifest)
                return json.dumps(manifest).encode()
            return run

        other_dialect = self.root / "dialect.zip"
        rewrite(archive, other_dialect, manifest_change(
            lambda m: m.update(dialect="postgresql" if self.dialect == "sqlite" else "sqlite")
        ))
        newer = self.root / "newer.zip"
        rewrite(archive, newer, manifest_change(lambda m: m.update(schema_revision="9999")))
        truncated = self.root / "truncated.zip"
        truncated.write_bytes(archive.read_bytes()[:-100])
        cases = [
            ("full", single, "full", None, "this restore needs a full backup"),
            ("full", archive, "yes", None, "confirmation does not match"),
            ("account", single, "full", self.home, "confirmation does not match"),
            ("full", other_dialect, "full", None, "restores only into"),
            ("full", newer, "full", None, "newer or unknown schema revision"),
            ("full", truncated, "full", None, "not a complete backup archive"),
        ]
        for kind, path, confirm, account, message in cases:
            with self.subTest(message):
                with self.assertRaisesRegex((restores.RestoreError, backups.BackupError), message):
                    self.restore(kind, path, confirm, account)
        with hold_maintenance_lock(self.paths, "command"):
            with self.assertRaisesRegex(ValueError, "operator command, backup or restore is running"):
                self.restore("full", archive)
        self.assertEqual(table_rows(self.db), before)
        self.assertEqual(len(list((self.root / "backups").iterdir())), 2)

    def test_an_unusable_current_database_is_refused(self) -> None:
        archive = self.backup()
        with write_connection(self.db) as connection, connection.begin():
            connection.execute(text("UPDATE alembic_version SET version_num = '0005'"))
        with self.assertRaisesRegex(restores.RestoreError, "current database cannot be used"):
            self.restore("full", archive)
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(), "0005")

    def test_an_archive_of_an_older_schema_is_migrated(self) -> None:
        paired = self.pair(self.home)
        self.write(self.home, "tools")
        archive = self.backup()
        older = self.root / "older.zip"
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(older, "w") as target:
            manifest = json.loads(source.read(backups.MANIFEST))
            manifest["schema_revision"] = "0006"
            for member in manifest["members"]:
                data = source.read(member["path"])
                if member.get("table") == "devices":
                    index = member["columns"].index("suspended_at")
                    lines = [json.loads(line) for line in data.decode().splitlines()]
                    data = "".join(json.dumps(row[:index] + row[index + 1:]) + "\n" for row in lines).encode()
                    del member["columns"][index]
                    member.update(bytes=len(data), sha256=digest(data))
                target.writestr(member["path"], data)
            target.writestr(backups.MANIFEST, json.dumps(manifest))
        restored = self.restore("full", older)
        self.assertEqual(restored.accounts, {self.home: 2})
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(), head_revision())
        self.assertIsNotNone(devices.authenticate(self.db, f"Bearer {paired.credential}"))
        self.assertEqual(len(table_rows(self.db)["objects"]), 1)

    def test_an_archive_of_revision_0008_restores_only_with_empty_domain_tables(self) -> None:
        self.write(self.home, "tools")
        archive = self.backup()

        def at_0008(path: Path, group_rows: list[list]) -> Path:
            """The archive as revision 0008 wrote it: with domain table members, ``inventory_groups`` holding rows."""
            with zipfile.ZipFile(archive) as source, zipfile.ZipFile(path, "w") as target:
                manifest = json.loads(source.read(backups.MANIFEST))
                manifest["schema_revision"] = "0008"
                for member in manifest["members"]:
                    target.writestr(member["path"], source.read(member["path"]))
                for table in backups.RETIRED_TABLES:
                    rows = group_rows if table == "inventory_groups" else []
                    data = "".join(json.dumps(row) + "\n" for row in rows).encode()
                    member = {
                        "path": f"tables/{table}.jsonl", "bytes": len(data), "sha256": digest(data), "table": table,
                        "columns": ["account_id", "id"], "rows": len(rows),
                    }
                    manifest["members"].append(member)
                    target.writestr(member["path"], data)
                target.writestr(backups.MANIFEST, json.dumps(manifest))
            return path

        with_rows = at_0008(self.root / "rows.zip", [[self.home, new_id()]])
        before = table_rows(self.db)
        with self.assertRaisesRegex(backups.BackupError, "inventory_groups holds inventory domain rows"):
            self.restore("full", with_rows)
        self.assertEqual(table_rows(self.db), before)
        restored = self.restore("full", at_0008(self.root / "empty.zip", []))
        self.assertEqual(restored.accounts, {self.home: 2})
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(), head_revision())
        self.assertEqual(table_rows(self.db)["objects"], before["objects"])

    def stage_replacement(self, account: str) -> None:
        """Leave a staging replacement with one staged document of ``account``, as a device would."""
        device = self.pair(account).device.id
        replacement, document = new_id(), {"kind": "group", "id": new_id(), "name": "staged"}
        with write_connection(self.db) as connection, connection.begin():
            data_id = connection.execute(
                text("SELECT data_id FROM account_data WHERE account_id = :a"), {"a": account}
            ).scalar_one()
            connection.execute(text(
                "INSERT INTO replacements (account_id, id, device_id, data_id, generation, head, state, created_at, "
                "updated_at, expires_at) VALUES (:a, :r, :d, :data, 1, 0, 'staging', :n, :n, '2999-01-01T00:00:00.000Z')"
            ), {"a": account, "r": replacement, "d": device, "data": data_id, "n": "2026-12-22T00:00:00.000Z"})
            connection.execute(text(
                "INSERT INTO replacement_pages VALUES (:a, :r, 1, 1, :h)"
            ), {"a": account, "r": replacement, "h": "0" * 64})
            connection.execute(text(
                "INSERT INTO replacement_documents VALUES (:a, :r, :i, 'group', 1, :doc, :h)"
            ), {"a": account, "r": replacement, "i": document["id"], "doc": json.dumps(document), "h": "0" * 64})

    def test_replacements_are_no_archive_content_and_a_restore_leaves_none(self) -> None:
        self.write(self.home, "tools")
        self.stage_replacement(self.home)
        archive = self.backup()
        self.assertFalse({"replacements", "replacement_pages", "replacement_documents"} & set(archive_rows(archive)))
        self.restore("full", archive)
        rows = table_rows(self.db)
        self.assertEqual((rows["replacements"], rows["replacement_pages"], rows["replacement_documents"]), ([], [], []))
        self.stage_replacement(self.home)
        self.restore("account", self.backup("account", self.home), account=self.home)
        rows = table_rows(self.db)
        self.assertEqual((rows["replacements"], rows["replacement_pages"], rows["replacement_documents"]), ([], [], []))

    def test_an_archive_of_revision_0009_restores(self) -> None:
        self.write(self.home, "tools")
        archive = self.backup()
        older = self.root / "older.zip"
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(older, "w") as target:
            manifest = json.loads(source.read(backups.MANIFEST))
            manifest["schema_revision"] = "0009"
            for member in manifest["members"]:
                target.writestr(member["path"], source.read(member["path"]))
            target.writestr(backups.MANIFEST, json.dumps(manifest))
        before = table_rows(self.db)
        restored = self.restore("full", older)
        self.assertEqual(restored.accounts, {self.home: 2})
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(), head_revision())
        self.assertEqual(table_rows(self.db)["objects"], before["objects"])

    def test_a_deleted_attachment_keeps_no_original_after_the_restore(self) -> None:
        holder = new_id()
        with account_transaction(self.db, self.home, 1) as transaction:
            transaction.publish([ObjectChange("attachment", {"kind": "attachment", "id": holder})])
        publish(self.db, self.paths, self.home, b"gone", holder=holder)
        with write_connection(self.db) as connection, connection.begin():
            connection.execute(text("UPDATE objects SET deleted = 1 WHERE id = :i"), {"i": holder})
        archive = self.backup()
        self.assertEqual(len(archive_rows(archive)["file_references"]), 1)
        self.restore("full", archive)
        rows = table_rows(self.db)
        self.assertEqual((rows["file_references"], rows["file_instances"]), ([], []))

    def crash(self, stage: str, kind: str, archive: Path, account: str | None = None) -> int:
        script = (
            "import os, sys\nfrom inventory_server import restores\nfrom inventory_server.cli import main\n"
            f"restores.stage_hook = lambda stage: os._exit(9) if stage == {stage!r} else None\n"
            "sys.exit(main('sync', sys.argv[1:]))\n"
        )
        arguments = ["--data-root", str(self.root), "restore", kind]
        arguments += [account, str(archive), "--confirm", account] if account else [str(archive), "--confirm", "full"]
        self.db.dispose()
        return subprocess.run(
            [sys.executable, "-c", script, *arguments], cwd=PYTHON, capture_output=True, text=True, timeout=120,
            env={**os.environ, **self.environment()},
        ).returncode

    def test_a_crash_at_any_stage_of_a_full_restore_keeps_the_old_state_or_completes_at_start(self) -> None:
        self.write(self.home, "tools")
        publish(self.db, self.paths, self.home, b"kept", holder=new_id())
        archive = self.backup()
        expected = {table: rows for table, rows in archive_rows(archive).items() if table not in VOLATILE}
        stages = ["verified", "pre-restore", "loaded", "originals", "activated"]
        if self.dialect == "sqlite":
            stages.insert(4, "marker")
        for stage in stages:
            with self.subTest(stage):
                generation = self.generation(self.home)
                self.write(self.home, f"before {stage}", generation)
                before = table_rows(self.db)
                self.assertEqual(self.crash(stage, "full", archive), 9)
                restores.recover_at_start(self.paths)
                self.assertFalse(self.paths.recovery_marker.exists())
                after = table_rows(self.db)
                if stage in ("marker", "activated"):
                    self.assertEqual({table: after[table] for table in expected}, expected)
                    self.assertEqual(self.generation(self.home), generation + 1)
                else:
                    self.assertEqual(after, before)
                    self.restore("full", archive)
                    self.assertEqual({table: table_rows(self.db)[table] for table in expected}, expected)
                FileStore(self.db, self.paths, 0).cleanup()
                self.assertEqual(sorted(tree(self.paths.originals / self.home).values()), [b"kept"])
        with serving("sync", self.root, self.environment()) as ready:
            self.assertEqual(ready["database"], "existing")

    def test_a_crash_at_any_stage_of_an_account_restore_keeps_the_old_state_or_completes(self) -> None:
        self.write(self.home, "tools")
        archive = self.backup("account", self.home)
        for stage in ("verified", "pre-restore", "loaded", "originals", "activated"):
            with self.subTest(stage):
                generation = self.generation(self.home)
                self.write(self.home, f"before {stage}", generation)
                before = table_rows(self.db)
                self.assertEqual(self.crash(stage, "account", archive, self.home), 9)
                after = table_rows(self.db)
                if stage == "activated":
                    self.assertEqual(len(after["objects"]), 1)
                    self.assertEqual(self.generation(self.home), generation + 1)
                else:
                    self.assertEqual(after, before)

    def test_an_account_restore_replaces_only_its_inventory_data(self) -> None:
        self.write(self.home, "tools")
        holder = new_id()
        publish(self.db, self.paths, self.home, b"kept", holder=holder)
        paired = self.pair(self.home)
        archive = self.backup("account", self.home)
        expected = archive_rows(archive)
        self.write(self.home, "later")
        # The archive's instance is released; the account holds the content again as a new instance,
        # which the restore reuses.
        unhold(self.db, self.home, holder)
        FileStore(self.db, self.paths, 0).cleanup()
        reused = publish(self.db, self.paths, self.home, b"kept")
        publish(self.db, self.paths, self.home, b"later", holder=new_id())
        with account_transaction(self.db, self.home, 1) as transaction:
            sync_service.register_device(transaction.connection, self.home, paired.device.id, 1)
        upload = FileStore(self.db, self.paths, 0).create(paired.device, digest(b"open"), 4)
        code = devices.create_pairing_code(self.db, self.home)
        kept = {table: table_rows(self.db)[table] for table in ("accounts", "account_profiles", "devices", "pairing_codes")}
        restored = self.restore("account", archive, self.home, account="home")
        self.assertEqual(restored.accounts, {self.home: 2})
        self.assertEqual(restored.pre_restore.name.split("-")[2], "account")
        rows = table_rows(self.db)
        for table in ("objects",):
            self.assertEqual(rows[table], expected[table], table)
        for table, content in kept.items():
            self.assertEqual(rows[table], content, table)
        self.assertEqual((rows["feed_entries"], rows["sync_devices"], rows["file_uploads"]), ([], [], []))
        self.assertEqual(rows["account_data"][0][2:], (2, 0, 0))
        self.assertEqual([(row[1], row[2], row[3]) for row in rows["file_references"]], [(reused, "attachment", holder)])
        self.assertTrue(devices.authenticate(self.db, f"Bearer {paired.credential}"))
        self.assertTrue(upload.id and code.code)
        files.FileStore(self.db, self.paths, 0).cleanup()
        # The dropped upload's staging file goes with the normal sweep after its grace time.
        self.assertEqual(sorted(tree(self.paths.originals / self.home / "files").values()), [b"kept"])

    def test_an_account_restore_refuses_another_account_or_a_missing_one(self) -> None:
        archive = self.backup("account", self.home)
        with self.assertRaisesRegex(accounts.AccountError, "does not exist"):
            self.restore("account", archive, confirm=self.home, account=new_id())

    def test_restore_commands_report_the_point_of_no_return_and_the_new_generation(self) -> None:
        self.write(self.home, "tools")
        archive = self.backup()
        result = self.command("restore", "full", str(archive), "--confirm", "full")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Point of no return", result.stdout)
        self.assertIn(f"Restored account {self.home}: generation 2.", result.stdout)
        self.assertEqual(self.command("restore", "full", str(archive)).returncode, 2)
        with serving("sync", self.root, self.environment()) as ready:
            self.assertEqual(ready["database"], "existing")


class SqliteRestoreTests(RestoreTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresRestoreTests(RestoreTests, PostgresDatabase, unittest.TestCase):
    def test_an_account_restore_leaves_other_accounts_byte_identical(self) -> None:
        other = accounts.create_account(self.db, "other").id
        for account in (self.home, other):
            self.write(account, "tools")
            publish(self.db, self.paths, account, account.encode(), holder=new_id())
            self.pair(account)
        archive = self.backup("account", self.home)
        self.write(self.home, "later")
        rows, originals = table_rows(self.db, other), tree(self.paths.originals / other)
        self.restore("account", archive, self.home, account="home")
        self.assertEqual(table_rows(self.db, other), rows)
        self.assertEqual(tree(self.paths.originals / other), originals)
        with self.assertRaisesRegex(restores.RestoreError, "belongs to another account"):
            self.restore("account", archive, confirm=other, account=other)

    def test_deleting_an_account_removes_its_account_backups_but_keeps_full_backups(self) -> None:
        other = accounts.create_account(self.db, "other").id
        own = self.backup("account", other)
        foreign = self.backup("account", self.home)
        full = self.backup()
        result = self.command("account", "delete", "other", "--confirm", "other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Removed 1 account backup(s)", result.stdout)
        self.assertFalse(own.exists())
        self.assertTrue(foreign.exists() and full.exists())

    def test_a_full_restore_brings_back_a_deleted_account_without_its_devices(self) -> None:
        other = accounts.create_account(self.db, "other").id
        paired = self.pair(other)
        archive = self.backup()
        accounts.delete_account(self.db, other, "other")
        restored = self.restore("full", archive)
        self.assertEqual(set(restored.accounts), {self.home, other})
        self.assertEqual(devices.list_devices(self.db, other), [])
        self.assertIsNone(devices.authenticate(self.db, f"Bearer {paired.credential}"))


if __name__ == "__main__":
    unittest.main()
