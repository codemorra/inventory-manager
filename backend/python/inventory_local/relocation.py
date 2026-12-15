"""Storage locations: planned relocation of the data and backup directories.

Port of ``storage-relocation.ts``. A plan is journaled in ``config/settings.json``
(``storage.relocation``) and carried out before SQLite is opened: each changed
directory is copied into a marked staging directory, verified by digest,
published under its target name, and its source is retired under a private
name. The settings switch makes the targets authoritative; until then every
failure rolls back to the sources. Names, markers and the journal are shared
with the TypeScript backend, so either backend completes a move the other one
began.
"""

import hashlib
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id
from inventory_domain.settings import parse_storage_cancel, parse_storage_change

from .exchange import create_private, finish
from .paths import LocalPaths, canonical_path, contains, storage_path
from .settings import Settings

KEYS = ("dataDirectory", "backupsDirectory")
MARKER = ".inventory-manager-move.json"
BLOCK = 1024 * 1024

type Move = dict
type Fault = Callable[[str], None]


def invalid() -> DomainError:
    return DomainError(
        "storage_location_invalid",
        "Choose separate, empty destination directories with sufficient access permissions.",
    )


def conflict() -> DomainError:
    return DomainError(
        "storage_location_conflict",
        "A storage change is already pending or data storage is explicitly overridden.",
    )


def _staging(move: Move, key: str) -> str:
    return f"{move['target'][key]}.inventory-move-{move['id']}"


def _previous(move: Move, key: str) -> str:
    return f"{move['source'][key]}.inventory-old-{move['id']}"


def _changed(move: Move) -> list[str]:
    return [key for key in KEYS if move["source"][key] != move["target"][key]]


def _exists(path: str) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False


def _directory(path: str) -> bool:
    """A real directory, never a link to one."""
    return stat.S_ISDIR(os.lstat(path).st_mode)


def _owned(path: str, move_id: str) -> bool:
    """Tell whether a directory carries this move's marker; any failure means no."""
    try:
        if not _directory(path):
            return False
        marker = os.path.join(path, MARKER)
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            return False
        with open(marker, encoding="utf-8") as file:
            content = json_values.loads(file.read())
        return isinstance(content, dict) and content.get("id") == move_id
    except (OSError, ValueError):
        return False


def _mark(path: str, move_id: str) -> None:
    if _owned(path, move_id):
        return
    with create_private(Path(path, MARKER)) as file:
        file.write(json_values.dumps({"id": move_id}).encode())
        finish(file)


def _empty_destination(path: str) -> None:
    if not _exists(path):
        return
    if not _directory(path) or os.listdir(path):
        raise invalid()


def _remove_entry(path: str) -> None:
    if stat.S_ISDIR(os.lstat(path).st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _remove_owned(path: str, move_id: str) -> None:
    if not _exists(path):
        return
    if not _directory(path):
        raise invalid()
    entries = os.listdir(path)
    if not _owned(path, move_id):
        if entries:
            raise invalid()
        os.rmdir(path)
        return
    # Retain ownership evidence until the contents are gone, including after a partial cleanup failure.
    for name in entries:
        if name != MARKER:
            _remove_entry(os.path.join(path, name))
    os.unlink(os.path.join(path, MARKER))
    os.rmdir(path)


def _digest(root: str) -> str:
    """Hash names, file bytes and empty directories without following links; the root marker is skipped."""
    total = hashlib.sha256()

    def visit(path: str, name: str) -> None:
        details = os.lstat(path)
        if stat.S_ISDIR(details.st_mode):
            total.update(json_values.dumps(["directory", name]).encode())
            for child in sorted(os.listdir(path)):
                if not name and child == MARKER:
                    continue
                visit(os.path.join(path, child), f"{name}/{child}")
        elif stat.S_ISREG(details.st_mode):
            total.update(json_values.dumps(["file", name, details.st_size]).encode())
            content = hashlib.sha256()
            with open(path, "rb") as file:
                while chunk := file.read(BLOCK):
                    content.update(chunk)
            total.update(content.digest())
        else:
            raise invalid()

    visit(root, "")
    return total.hexdigest()


def _sync_files(root: str) -> None:
    for entry in os.scandir(root):
        if entry.is_dir(follow_symlinks=False):
            _sync_files(entry.path)
        else:
            descriptor = os.open(entry.path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def _check_database(directory: str) -> None:
    path = Path(directory, "inventory.db")
    if not path.is_file():
        raise invalid()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise invalid()


def _validate_move(base: LocalPaths, move: Move) -> None:
    """Validate against active and fixed paths before any destructive file system operation."""
    base.located(move["target"]).validate()
    for key in _changed(move):
        for source in move["source"].values():
            if contains(source, move["target"][key]) or contains(move["target"][key], source):
                raise invalid()
        # Re-resolve at execution time too; a changed link must never redirect the move.
        for path in (move["source"][key], move["target"][key], _staging(move, key), _previous(move, key)):
            if canonical_path(path) != path:
                raise invalid()


class StorageLocations:
    """Active paths and revision-checked relocation plans of one runtime. Thread-safe."""

    def __init__(self, paths: LocalPaths, settings: Settings):
        self.paths = paths
        self.settings = settings

    @property
    def movable(self) -> bool:
        return not self.paths.database_override and self.paths.database == self.paths.data / "inventory.db"

    def read(self) -> dict:
        """Return the active locations, the defaults and the relocation status.

        Raises:
            DomainError: ``application_settings_unavailable``.
        """
        state = self.settings.read_storage_state()
        relocation = state["storage"].get("relocation")
        paths = self.paths
        return {
            "revision": state["revision"],
            "paths": {
                "dataDirectory": str(paths.data), "backupsDirectory": str(paths.backups),
                "databasePath": str(paths.database), "settingsPath": str(paths.settings),
                "logsDirectory": str(paths.logs), "tempDirectory": str(paths.temp),
            },
            "defaults": {
                "dataDirectory": str(paths.root / "data"), "backupsDirectory": str(paths.root / "backups"),
            },
            "dataMovable": self.movable,
            "pending": relocation["target"] if relocation and relocation["phase"] == "pending" else None,
            "cleanupPending": bool(relocation) and relocation["phase"] == "cleanup",
            "moveFailed": state["storage"].get("moveFailed", False),
        }

    def schedule(self, body: object) -> dict:
        """Journal a move to empty destination directories; it is carried out by ``complete_storage_relocation``.

        Raises:
            InputError: Invalid input.
            DomainError: ``storage_location_conflict`` while a move is journaled or the database
                is fixed, ``storage_location_invalid`` for unusable destinations, and settings errors.
        """
        data = parse_storage_change(body)

        def plan(storage: dict) -> dict:
            if storage.get("relocation"):
                raise conflict()
            source = {key: canonical_path(getattr(self.paths, attribute)) for key, attribute in (
                ("dataDirectory", "data"), ("backupsDirectory", "backups"),
            )}
            target = {key: canonical_path(storage_path(data[key])) for key in KEYS}
            if not self.movable and target["dataDirectory"] != source["dataDirectory"]:
                raise conflict()
            move = {"id": new_id(), "phase": "pending", "source": source, "target": target}
            try:
                _validate_move(self.paths, move)
                for key in _changed(move):
                    _empty_destination(target[key])
            except Exception as error:
                raise invalid() from error
            following = {key: value for key, value in storage.items() if key != "moveFailed"}
            return {**following, "relocation": move} if _changed(move) else following

        self.settings.update_storage(data["expected_revision"], plan)
        return self.read()

    def cancel(self, body: object) -> dict:
        """Discard a journaled move that has not started its cleanup phase.

        Raises:
            InputError: Invalid input.
            DomainError: ``storage_location_conflict`` during cleanup, and settings errors.
        """
        revision = parse_storage_cancel(body)

        def discard(storage: dict) -> dict:
            relocation = storage.get("relocation")
            if relocation and relocation["phase"] == "cleanup":
                raise conflict()
            return {key: value for key, value in storage.items() if key not in {"relocation", "moveFailed"}}

        self.settings.update_storage(revision, discard)
        return self.read()


def _rollback(move: Move) -> None:
    for key in _changed(move):
        old = _previous(move, key)
        if _exists(old):
            if not _owned(old, move["id"]) or _exists(move["source"][key]):
                raise invalid()
            os.rename(old, move["source"][key])
        if not _exists(move["source"][key]):
            raise invalid()
        if _owned(move["source"][key], move["id"]):
            os.unlink(os.path.join(move["source"][key], MARKER))
        if _owned(move["target"][key], move["id"]):
            _remove_owned(move["target"][key], move["id"])
        if _owned(_staging(move, key), move["id"]):
            _remove_owned(_staging(move, key), move["id"])


def _copy(source: str, stage: str) -> None:
    for name in os.listdir(source):
        if name == MARKER:
            continue
        origin, destination = os.path.join(source, name), os.path.join(stage, name)
        if _exists(destination):
            raise FileExistsError(destination)
        if stat.S_ISDIR(os.lstat(origin).st_mode):
            shutil.copytree(origin, destination, symlinks=True, copy_function=shutil.copy)
        else:
            shutil.copy(origin, destination, follow_symlinks=False)


def _move(base: LocalPaths, move: Move, fault: Fault) -> None:
    """Copy, verify and publish every changed directory, retiring its source under a private name."""
    for key in _changed(move):
        old = _previous(move, key)
        source = old if _exists(old) else move["source"][key]
        if source == old and not _owned(old, move["id"]):
            raise invalid()
        source_digest = _digest(source)
        if _owned(move["target"][key], move["id"]):
            if _digest(move["target"][key]) != source_digest:
                raise invalid()
        else:
            _empty_destination(move["target"][key])
            stage = _staging(move, key)
            if _exists(stage):
                _remove_owned(stage, move["id"])
            os.makedirs(stage, mode=0o700)
            _mark(stage, move["id"])
            _copy(source, stage)
            _sync_files(stage)
            fault(f"copied:{key}")
            if _digest(stage) != source_digest or _digest(source) != source_digest:
                raise invalid()
            if key == "dataDirectory":
                _check_database(stage)
            if _exists(move["target"][key]):
                os.rmdir(move["target"][key])
            os.rename(stage, move["target"][key])
            fault(f"published:{key}")
        if source != old:
            _mark(source, move["id"])
            os.rename(source, old)
            fault(f"retired:{key}")


def complete_storage_relocation(
    base: LocalPaths, on_failure: Callable[[Exception], None] | None = None, fault: Fault | None = None,
) -> None:
    """Finish or roll back a journaled move before any application database is opened.

    A failure before activation rolls back and records ``moveFailed``; a failed
    cleanup of retired sources is retried at the next start.

    Args:
        base: The locations without stored directories.
        on_failure: Receives errors that were handled by rollback or deferred cleanup.
        fault: Test hook called after each durable step; raising simulates an interruption.

    Raises:
        DomainError, OSError: Settings or rollback failures; the journal is then kept.
    """
    fault = fault or (lambda _step: None)
    report = on_failure or (lambda _error: None)
    settings = Settings(base.settings)
    state = settings.read_storage_state()
    move = state["storage"].get("relocation")
    if not move:
        return
    if move["phase"] == "pending":
        try:
            if base.database_override and move["source"]["dataDirectory"] != move["target"]["dataDirectory"]:
                raise conflict()
            active = base.located(state["storage"])
            if (
                canonical_path(active.data) != move["source"]["dataDirectory"]
                or canonical_path(active.backups) != move["source"]["backupsDirectory"]
            ):
                raise conflict()
            _validate_move(base, move)
            _move(base, move, fault)
            journal = move
            state = settings.update_storage(state["revision"], lambda storage: {
                **storage, **journal["target"], "moveFailed": False, "relocation": {**journal, "phase": "cleanup"},
            })
            move = state["storage"]["relocation"]
        except Exception as error:
            report(error)
            _rollback(move)
            settings.update_storage(state["revision"], lambda storage: {
                **{key: value for key, value in storage.items() if key != "relocation"}, "moveFailed": True,
            })
            return
        fault("activated")
    # Activated targets are authoritative. A failed source cleanup is retried at the next start.
    try:
        for key in _changed(move):
            old = _previous(move, key)
            if _exists(old):
                if not _owned(move["target"][key], move["id"]):
                    raise invalid()
                _remove_owned(old, move["id"])
                fault(f"cleaned:{key}")
        for key in _changed(move):
            if _owned(move["target"][key], move["id"]):
                os.unlink(os.path.join(move["target"][key], MARKER))
        settings.update_storage(state["revision"], lambda storage: {
            key: value for key, value in storage.items() if key != "relocation"
        })
    except Exception as error:
        report(error)
