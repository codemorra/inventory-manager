"""Verify the backup of a 1.1.0 data root before the first Python start, on copies of the 1.1.0 corpus."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from inventory_local.paths import LocalPaths
from inventory_local.settings import Settings
from inventory_local.upgrade_backup import BACKUP_DIRECTORY, MARKER, UpgradeBackupFailed, ensure_python_runtime

BACKEND = Path(__file__).resolve().parents[2]
FIXTURES = BACKEND / "test" / "fixtures" / "compatibility-1.1.0"
LOCK = ".runtime-lock.sqlite"


class Crash(BaseException):
    """Simulates a process that ends without any cleanup."""


def tree(root: Path, ignore: tuple[str, ...] = (BACKUP_DIRECTORY, MARKER, LOCK)) -> dict[str, str]:
    """Relative path to content hash of every file below ``root``, as the way back must reproduce it."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not any(part in ignore for part in path.relative_to(root).parts)
        and not path.name.startswith(LOCK)
    }


def dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        return list(db.iterdump())


class UpgradeBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.directory / "root"
        (self.root / "data" / "attachments").mkdir(parents=True)
        (self.root / "config" / "desktop").mkdir(parents=True)
        shutil.copyfile(FIXTURES / "inventory.db", self.root / "data" / "inventory.db")
        shutil.copyfile(FIXTURES / "attachment.txt", self.root / "data" / "attachments" / "original.blob")
        (self.root / "config" / "settings.json").write_text('{\n  "version": 1\n}\n')
        (self.root / "config" / "desktop" / "state.json").write_text("{}")
        if os.name != "nt":
            # Chromium leaves links in its user data while the desktop starts the backend.
            (self.root / "config" / "desktop" / "SingletonCookie").symlink_to("1234567890")
        # The lock is held by the caller and belongs to the running process, not to the data.
        (self.root / "config" / LOCK).write_bytes(b"lock")
        self.base = LocalPaths.for_root(self.root)

    def backups(self) -> list[Path]:
        directory = self.root / BACKUP_DIRECTORY
        return sorted(directory.iterdir()) if directory.exists() else []

    def test_first_start_publishes_a_verified_copy_and_the_marker_once(self) -> None:
        before = tree(self.root)
        database = dump(self.root / "data" / "inventory.db")
        backup = ensure_python_runtime(self.base)
        self.assertEqual(self.backups(), [backup])
        self.assertTrue(backup.name.startswith("python-"))
        manifest = json.loads((backup / "manifest.json").read_text())
        self.assertEqual(manifest["locations"], {"config": str(self.root / "config"), "data": str(self.root / "data")})
        for entry in manifest["files"]:
            content = (backup / entry["location"] / entry["path"]).read_bytes()
            self.assertEqual((len(content), hashlib.sha256(content).hexdigest()), (entry["byte_size"], entry["sha256"]))
        self.assertEqual(
            sorted(f"{entry['location']}/{entry['path']}" for entry in manifest["files"]),
            ["config/settings.json", "data/attachments/original.blob", "data/inventory.db"],
        )
        self.assertEqual(dump(backup / "data" / "inventory.db"), database)
        self.assertEqual(tree(self.root), before)
        self.assertEqual(json.loads((self.root / "config" / MARKER).read_text())["upgrade_backup"], backup.name)
        self.assertEqual(sorted(path.name for path in backup.iterdir()), ["config", "data", "manifest.json"])
        self.assertIsNone(ensure_python_runtime(self.base))
        self.assertEqual(self.backups(), [backup])

    def test_a_root_without_application_data_only_receives_the_marker(self) -> None:
        empty = LocalPaths.for_root(self.directory / "empty")
        (self.directory / "empty" / "config").mkdir(parents=True)
        self.assertIsNone(ensure_python_runtime(empty))
        self.assertTrue((self.directory / "empty" / "config" / MARKER).is_file())
        self.assertFalse((self.directory / "empty" / BACKUP_DIRECTORY).exists())

    def test_relocated_data_and_an_independent_database_are_backed_up_from_their_locations(self) -> None:
        moved = self.directory / "elsewhere"
        shutil.move(self.root / "data", moved)
        Settings(self.base.settings).update_storage(0, lambda storage: {**storage, "dataDirectory": str(moved)})
        independent = self.directory / "independent" / "inventory.db"
        independent.parent.mkdir()
        shutil.move(moved / "inventory.db", independent)
        base = LocalPaths.for_root(self.root, independent)
        backup = ensure_python_runtime(base)
        manifest = json.loads((backup / "manifest.json").read_text())
        self.assertEqual(manifest["locations"]["data"], str(moved))
        self.assertEqual(manifest["locations"]["database"], str(independent.parent))
        self.assertTrue((backup / "database" / "inventory.db").is_file())
        self.assertTrue((backup / "data" / "attachments" / "original.blob").is_file())
        self.assertFalse((backup / "data" / "inventory.db").exists())

    def test_too_little_space_stops_before_any_change(self) -> None:
        before = tree(self.root)
        with self.assertRaisesRegex(UpgradeBackupFailed, "not enough free space"):
            ensure_python_runtime(self.base, free_space=lambda _path: 1024)
        # The reserve of 10 % (at least 64 MiB) is part of the requirement.
        with self.assertRaisesRegex(UpgradeBackupFailed, "not enough free space"):
            ensure_python_runtime(self.base, free_space=lambda _path: 64 * 1024 * 1024)
        self.assertEqual((tree(self.root), self.backups()), (before, []))
        self.assertFalse((self.root / "config" / MARKER).exists())
        self.assertIsNotNone(ensure_python_runtime(self.base, free_space=lambda _path: 1 << 40))

    @unittest.skipIf(os.name == "nt", "Creating links needs privileges on Windows")
    def test_an_unsupported_entry_stops_before_any_change(self) -> None:
        (self.root / "data" / "attachments" / "link.blob").symlink_to(self.root / "config" / "settings.json")
        before = tree(self.root)
        with self.assertRaisesRegex(UpgradeBackupFailed, "neither a regular file nor a directory"):
            ensure_python_runtime(self.base)
        self.assertEqual((tree(self.root), self.backups()), (before, []))
        self.assertFalse((self.root / "config" / MARKER).exists())

    def test_a_copy_that_does_not_match_its_source_is_never_published(self) -> None:
        def damage(step: str) -> None:
            if step == "copied":
                next((self.root / BACKUP_DIRECTORY).glob(".incomplete-*/data/attachments/original.blob")).write_bytes(b"x")

        before = tree(self.root)
        with self.assertRaisesRegex(UpgradeBackupFailed, "does not match its source"):
            ensure_python_runtime(self.base, fault=damage)
        self.assertEqual((tree(self.root), self.backups()), (before, []))
        self.assertFalse((self.root / "config" / MARKER).exists())

    def test_an_interrupted_run_is_repeated_and_leaves_exactly_one_new_copy_before_publication(self) -> None:
        before = tree(self.root)
        for step in ("copied", "verified"):
            with self.subTest(step=step):
                def crash(reached: str, step: str = step) -> None:
                    if reached == step:
                        raise Crash

                with self.assertRaises(Crash):
                    ensure_python_runtime(self.base, fault=crash)
                self.assertEqual([path.name.split("-")[0] for path in self.backups()], [".incomplete"])
                self.assertFalse((self.root / "config" / MARKER).exists())
                self.assertEqual(tree(self.root), before)
                backup = ensure_python_runtime(self.base)
                # The unfinished copy of the earlier run is gone.
                self.assertEqual(self.backups(), [backup])
                (self.root / "config" / MARKER).unlink()
                shutil.rmtree(backup)

    def test_a_crash_after_publication_may_leave_a_second_copy_but_never_deletes_one(self) -> None:
        def crash(reached: str) -> None:
            if reached == "published":
                raise Crash

        with self.assertRaises(Crash):
            ensure_python_runtime(self.base, fault=crash)
        first = self.backups()
        self.assertEqual(len(first), 1)
        self.assertFalse((self.root / "config" / MARKER).exists())
        second = ensure_python_runtime(self.base)
        self.assertEqual(self.backups(), sorted([*first, second]))
        self.assertTrue((self.root / "config" / MARKER).is_file())

    def test_the_way_back_reproduces_the_1_1_0_root(self) -> None:
        before = tree(self.root)
        original = dump(self.root / "data" / "inventory.db")
        backup = ensure_python_runtime(self.base)
        # What Python does afterwards: settings revision, data changes and a removed original.
        Settings(self.base.settings).update_storage(0, lambda storage: storage)
        with closing(sqlite3.connect(self.root / "data" / "inventory.db")) as db:
            db.execute("DELETE FROM inventories")
            db.commit()
        (self.root / "data" / "attachments" / "original.blob").unlink()
        (self.root / "data" / "attachments" / "new.blob").write_bytes(b"new")
        self.assertNotEqual(tree(self.root), before)
        # The documented procedure: replace the contents of config/ (keeping Electron's desktop/ folder and the
        # runtime lock) and the data directory by the copy.
        for entry in (self.root / "config").iterdir():
            if entry.name != "desktop" and not entry.name.startswith(LOCK):
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        shutil.copytree(backup / "config", self.root / "config", dirs_exist_ok=True)
        shutil.rmtree(self.root / "data")
        shutil.copytree(backup / "data", self.root / "data")
        # SQLite rewrites the page layout, so the database is compared by content.
        restored = tree(self.root)
        restored.pop("data/inventory.db")
        before.pop("data/inventory.db")
        self.assertEqual(restored, before)
        self.assertEqual(dump(self.root / "data" / "inventory.db"), original)
        self.assertFalse((self.root / "config" / MARKER).exists())
        # The restored database is the 1.1.0 database; a start with the next version backs up again.
        self.assertIsNotNone(ensure_python_runtime(self.base))


class UpgradeBackupProcessTest(unittest.TestCase):
    def test_the_first_real_start_backs_up_and_the_second_does_not(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            shutil.copyfile(FIXTURES / "inventory.db", root / "data" / "inventory.db")
            original = dump(root / "data" / "inventory.db")
            for attempt in (1, 2):
                process = subprocess.Popen(
                    [sys.executable, "-m", "inventory_local", "--data-root", directory, "--port", "0", "--desktop-control"],
                    cwd=BACKEND / "python", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    readiness = json.loads(process.stdout.readline())
                    self.assertEqual(readiness["event"], "ready")
                finally:
                    # Closing the control stream is the orderly stop.
                    process.stdin.close()
                    process.communicate(timeout=30)
                self.assertEqual(process.returncode, 0)
                backups = sorted((root / BACKUP_DIRECTORY).iterdir())
                # The root backup of the first Python start and the database backup of the schema migration.
                self.assertEqual([path.name.split("-")[0] for path in backups], ["python", "schema"], attempt)
            self.assertEqual(dump(backups[0] / "data" / "inventory.db"), original)
            self.assertEqual(dump(backups[1] / "inventory.db"), original)
            self.assertEqual(
                json.loads((root / "config" / MARKER).read_text())["upgrade_backup"], backups[0].name,
            )

    @unittest.skipIf(os.name == "nt", "Creating links needs privileges on Windows")
    def test_startup_stops_with_a_readable_error_and_changes_nothing(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data" / "attachments").mkdir(parents=True)
            (root / "config").mkdir()
            shutil.copyfile(FIXTURES / "inventory.db", root / "data" / "inventory.db")
            (root / "data" / "attachments" / "link.blob").symlink_to(root / "data" / "inventory.db")
            before = tree(root, ignore=(BACKUP_DIRECTORY, MARKER, LOCK, "logs"))
            failed = subprocess.run(
                [sys.executable, "-m", "inventory_local", "--data-root", directory, "--port", "0"],
                cwd=BACKEND / "python", capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(failed.stdout, "")
            self.assertIn("neither a regular file nor a directory", failed.stderr)
            self.assertEqual(tree(root, ignore=(BACKUP_DIRECTORY, MARKER, LOCK, "logs")), before)
            self.assertFalse((root / "config" / "settings.json").exists())
            self.assertFalse((root / BACKUP_DIRECTORY).exists())


if __name__ == "__main__":
    unittest.main()
