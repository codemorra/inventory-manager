"""Originals of the accounts: resumable uploads, immutable published instances and their holds.

Layout below ``data/originals/<account-id>/``: ``staging/<upload-id>`` (private, written by the
upload's device) and ``files/<instance-id>`` (published, read-only). An instance of an upload takes
the upload's ID, so a publication interrupted by a crash is found again from the database alone. IDs
are random, never the hash: a new instance of a hash never collides with an older one being released.

No database transaction stays open while bytes move: an upload appends and fsyncs first, then confirms
the new offset in a short transaction. Publication is ordered so a crash leaves a recoverable state:
insert the instance as ``pending`` → move the verified file into ``files/`` → in one transaction
re-check the device, mark the instance ``published``, hold it for the device and drop the upload.
:meth:`FileStore.recover` completes or discards ``pending`` instances at server start.

An instance stays while a reference holds it (``file_references``: kinds ``attachment``, ``upload``,
``case``, ``backup``), written in the holder's own transaction through :func:`add_reference` and
:func:`remove_references`. :meth:`FileStore.cleanup` releases an instance without references in
stages, each repeatable after a crash: mark it ``releasing`` (no new reference can target it, a new
upload of the hash publishes a new instance) → delete its file → delete its row.

Nothing here reveals another account's content: lookups are always by account, and an account
learns only whether it holds a hash itself.
"""

import hashlib
import logging
import os
import re
import shutil
import stat
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Connection, Engine, delete, exists, func, insert, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError

from inventory_domain.identity import new_id

from .database import write_connection
from .devices import Device, DeviceRevoked, require_device
from .root import ServerPaths
from .schema import HOLDER_KINDS, accounts, file_instances, file_references, file_uploads

SHA256 = re.compile(r"[0-9a-f]{64}\Z")
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
# An upload expires a day after its last confirmed write; a hold a day after it was granted.
UPLOAD_LIFETIME = timedelta(hours=24)
HOLD_LIFETIME = timedelta(hours=24)
UPLOADS_PER_DEVICE = 64
MAX_BYTE_SIZE = 2**63 - 1
# A staging file is created just before its upload row commits; younger ones are never swept.
STAGING_GRACE = timedelta(hours=1)
CLEANUP_INTERVAL_SECONDS = 600
READ_BUFFER = 1024 * 1024
logger = logging.getLogger("inventory_server.files")


class FileError(Exception):
    """A refused file operation; nothing was confirmed beyond ``offset``.

    Attributes:
        code: Stable error code (see ``transfers.STATUS``).
        offset: The confirmed upload offset, where the client should continue, if it applies.
    """

    def __init__(self, code: str, message: str, offset: int | None = None):
        super().__init__(message)
        self.code = code
        self.offset = offset


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A published original as a device may see it."""

    sha256: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class Upload:
    """An open upload: ``received`` bytes are durable and confirmed."""

    id: str
    device_id: str
    sha256: str
    byte_size: int
    received: int
    expires_at: str


def _now() -> datetime:
    return datetime.now(UTC)


def _text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _write(fd: int, data: bytes | memoryview) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_file(sha256: object, byte_size: object) -> tuple[str, int]:
    """Validate a declared original.

    Raises:
        FileError: ``invalid_file`` for anything but a lowercase hex SHA-256 and a size from 0 to 2^63-1.
    """
    if not isinstance(sha256, str) or not SHA256.match(sha256):
        raise FileError("invalid_file", "The SHA-256 must be 64 lowercase hexadecimal characters.")
    if type(byte_size) is not int or not 0 <= byte_size <= MAX_BYTE_SIZE:
        raise FileError("invalid_file", "The byte size must be a non-negative integer.")
    return sha256, byte_size


def verify(path: Path, sha256: str, byte_size: int) -> bool:
    """Whether the regular file at ``path`` has exactly ``byte_size`` bytes with ``sha256``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as file:
        status = os.fstat(file.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_size != byte_size:
            return False
        digest = hashlib.sha256()
        while chunk := file.read(READ_BUFFER):
            digest.update(chunk)
    return digest.hexdigest() == sha256


def _upsert(connection: Connection, table=file_references):
    return (postgresql if connection.dialect.name == "postgresql" else sqlite).insert(table)


def hold(connection: Connection, account_id: str, instance_id: str, device_id: str, now: datetime) -> None:
    """Hold an instance for a device until it binds the file (``upload`` reference, renewed on every grant)."""
    expires = _text(now + HOLD_LIFETIME)
    statement = _upsert(connection).values(
        account_id=account_id, instance_id=instance_id, holder_kind="upload", holder_id=device_id, expires_at=expires,
    )
    connection.execute(statement.on_conflict_do_update(
        index_elements=["account_id", "instance_id", "holder_kind", "holder_id"], set_={"expires_at": expires},
    ))


def published(connection: Connection, account_id: str, sha256: str, lock: bool = False):
    """The account's published instance of ``sha256`` (``id``, ``byte_size``), or ``None``.

    Args:
        lock: Lock the row until commit (PostgreSQL), so it cannot start being released while a
            reference to it is added; a release committed meanwhile makes the row disappear here.
    """
    query = select(file_instances.c.id, file_instances.c.byte_size).where(
        file_instances.c.account_id == account_id, file_instances.c.sha256 == sha256,
        file_instances.c.state == "published",
    )
    return connection.execute(query.with_for_update(read=True) if lock else query).one_or_none()


def add_reference(
    connection: Connection, account_id: str, sha256: str, holder_kind: str, holder_id: str, byte_size: int | None = None,
) -> str:
    """Hold the account's published instance of ``sha256`` for a holder, inside the holder's transaction.

    Adding the same reference again changes nothing.

    Args:
        byte_size: The size the holder expects, checked against the instance if given.

    Returns:
        The instance ID.

    Raises:
        FileError: ``file_not_found`` if the account has no published instance of the hash (also while
            one is being released), ``hash_mismatch`` if its size differs.
        ValueError: An unknown holder kind.
    """
    if holder_kind not in HOLDER_KINDS:
        raise ValueError(f"Unknown holder kind {holder_kind}.")
    instance = published(connection, account_id, sha256, lock=True)
    if instance is None:
        raise FileError("file_not_found", "The original is not stored on the server.")
    if byte_size is not None and instance.byte_size != byte_size:
        raise FileError("hash_mismatch", "The byte size does not match the stored original.")
    statement = _upsert(connection).values(
        account_id=account_id, instance_id=instance.id, holder_kind=holder_kind, holder_id=holder_id, expires_at=None,
    )
    connection.execute(statement.on_conflict_do_nothing(
        index_elements=["account_id", "instance_id", "holder_kind", "holder_id"],
    ))
    return instance.id


def remove_references(connection: Connection, account_id: str, holder_kind: str, holder_ids: Iterable[str]) -> None:
    """Drop every reference of the given holders, inside the holders' transaction; cleanup then releases
    instances nothing else holds."""
    ids = list(holder_ids)
    if ids:
        connection.execute(delete(file_references).where(
            file_references.c.account_id == account_id, file_references.c.holder_kind == holder_kind,
            file_references.c.holder_id.in_(ids),
        ))


def remove_account_files(paths: ServerPaths, account_id: str) -> None:
    """Delete the originals tree of a deleted account; :meth:`FileStore.cleanup` finishes an interrupted removal.

    Raises:
        ValueError: ``account_id`` is not a UUID (never a path).
        OSError: The tree cannot be removed.
    """
    if not UUID_TEXT.match(account_id):
        raise ValueError("Not an account ID.")
    tree = paths.originals / account_id
    if tree.exists():
        shutil.rmtree(tree)


class Append:
    """One upload request writing into the staging file; use through :meth:`FileStore.append`."""

    def __init__(self, store: "FileStore", account_id: str, upload: Upload, fd: int):
        self.store = store
        self.account_id = account_id
        self.upload = upload
        self.fd = fd
        self.position = upload.received
        self.discard = False

    @property
    def remaining(self) -> int:
        return self.upload.byte_size - self.position

    def write(self, chunk: bytes) -> None:
        """Append ``chunk`` durably later (see :meth:`finish`).

        Raises:
            FileError: ``upload_too_large`` past the declared size (the whole request is then discarded),
                ``insufficient_storage`` when free space falls below the reserve or the disk is full.
        """
        if len(chunk) > self.remaining:
            self.discard = True
            raise FileError("upload_too_large", "The upload is longer than its declared size.", self.upload.received)
        if not chunk:
            return
        if _free_bytes(self.store.originals) < self.store.free_space_reserve + len(chunk):
            raise FileError("insufficient_storage", "The server has too little free space.")
        try:
            _write(self.fd, chunk)
        except OSError as error:
            if error.errno in (28, 122):  # ENOSPC, EDQUOT
                raise FileError("insufficient_storage", "The server has too little free space.") from error
            raise
        self.position += len(chunk)

    def finish(self) -> int:
        """Drop unconfirmable bytes, fsync and confirm the new offset; always closes the file.

        Returns:
            The confirmed offset.
        """
        try:
            keep = self.upload.received if self.discard else self.position
            os.ftruncate(self.fd, keep)
            os.fsync(self.fd)
            if keep != self.upload.received:
                now = _now()
                with write_connection(self.store.engine) as connection, connection.begin():
                    changed = connection.execute(update(file_uploads).where(
                        file_uploads.c.account_id == self.account_id, file_uploads.c.id == self.upload.id,
                        file_uploads.c.received == self.upload.received,
                    ).values(received=keep, expires_at=_text(now + UPLOAD_LIFETIME))).rowcount
                if not changed:
                    raise FileError("upload_not_found", "The upload does not exist.")
            return keep
        finally:
            os.close(self.fd)
            self.store._release(self.account_id, self.upload.id)


class FileStore:
    """Originals of all accounts below one server root.

    Thread-safe; one per server process (the root lock keeps a second process out). Requests of one
    upload are serialized: a second request while one runs is refused with ``upload_busy``.
    """

    def __init__(self, engine: Engine, paths: ServerPaths, free_space_reserve: int):
        """
        Args:
            free_space_reserve: Bytes that uploads must leave free on the originals' file system.
        """
        self.engine = engine
        self.paths = paths
        self.originals = paths.originals
        self.free_space_reserve = free_space_reserve
        self._busy: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    # Layout

    def _directory(self, path: Path) -> Path:
        path.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise OSError(f"The managed directory {path.name} is not a regular directory.")
        return path

    def _account(self, account_id: str) -> Path:
        return self._directory(self.originals / account_id)

    def staging(self, account_id: str) -> Path:
        return self._directory(self._account(account_id) / "staging")

    def files(self, account_id: str) -> Path:
        return self._directory(self._account(account_id) / "files")

    # Uploads

    def _claim(self, account_id: str, upload_id: str) -> None:
        with self._lock:
            if (account_id, upload_id) in self._busy:
                raise FileError("upload_busy", "Another request is writing this upload.")
            self._busy.add((account_id, upload_id))

    def _release(self, account_id: str, upload_id: str) -> None:
        with self._lock:
            self._busy.discard((account_id, upload_id))

    @contextmanager
    def _claimed(self, account_id: str, upload_id: str) -> Iterator[None]:
        self._claim(account_id, upload_id)
        try:
            yield
        finally:
            self._release(account_id, upload_id)

    def create(self, device: Device, sha256: object, byte_size: object) -> StoredFile | Upload:
        """Start an upload of a declared original, or hold the account's instance if it has one.

        Returns:
            The held :class:`StoredFile` if the account already has the content, else the new :class:`Upload`.

        Raises:
            FileError: ``invalid_file``, ``too_many_uploads``, ``insufficient_storage``.
            DeviceRevoked: The device may no longer write.
        """
        sha256, byte_size = check_file(sha256, byte_size)
        account = device.account_id
        now = _now()
        with write_connection(self.engine) as connection, connection.begin():
            require_device(connection, account, device.id)
            instance = published(connection, account, sha256, lock=True)
            if instance is not None:
                if instance.byte_size != byte_size:
                    raise FileError("hash_mismatch", "The byte size does not match the content with this SHA-256.")
                hold(connection, account, instance.id, device.id, now)
                return StoredFile(sha256, byte_size)
            open_uploads = connection.execute(select(func.count()).select_from(file_uploads).where(
                file_uploads.c.account_id == account, file_uploads.c.device_id == device.id,
                file_uploads.c.expires_at > _text(now),
            )).scalar_one()
            if open_uploads >= UPLOADS_PER_DEVICE:
                raise FileError("too_many_uploads", "The device has too many open uploads.")
            staging = self.staging(account)
            if _free_bytes(staging) < byte_size + self.free_space_reserve:
                raise FileError("insufficient_storage", "The server has too little free space.")
            upload = Upload(new_id(), device.id, sha256, byte_size, 0, _text(now + UPLOAD_LIFETIME))
            connection.execute(insert(file_uploads).values(
                account_id=account, id=upload.id, device_id=device.id, sha256=sha256, byte_size=byte_size, received=0,
                created_at=_text(now), expires_at=upload.expires_at,
            ))
            # Created before the commit: a crash in between leaves a staging file without row, which
            # cleanup removes; never a row without its file.
            os.close(os.open(staging / upload.id, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        logger.info("Upload created", extra={"account": account, "device": device.id, "upload": upload.id})
        return upload

    def _upload(self, connection: Connection, device: Device, upload_id: str) -> Upload:
        if not UUID_TEXT.match(upload_id):
            raise FileError("upload_not_found", "The upload does not exist.")
        row = connection.execute(select(file_uploads).where(
            file_uploads.c.account_id == device.account_id, file_uploads.c.id == upload_id,
            file_uploads.c.device_id == device.id, file_uploads.c.expires_at > _text(_now()),
        )).one_or_none()
        if row is None:
            raise FileError("upload_not_found", "The upload does not exist.")
        return Upload(row.id, row.device_id, row.sha256, row.byte_size, row.received, row.expires_at)

    def upload(self, device: Device, upload_id: str) -> Upload:
        """The device's open upload.

        Raises:
            FileError: ``upload_not_found``, also for an expired upload or one of another device or account.
        """
        with self.engine.connect() as connection:
            return self._upload(connection, device, upload_id)

    def append(self, device: Device, upload_id: str, offset: int) -> Append:
        """Open the upload for appending at ``offset``; the caller writes chunks, then calls ``finish``.

        Raises:
            FileError: ``upload_not_found``, ``upload_busy``, ``offset_mismatch`` (with the confirmed
                offset), ``insufficient_storage``.
        """
        upload = self.upload(device, upload_id)
        account = device.account_id
        self._claim(account, upload.id)
        try:
            # Re-read under the claim: a request that finished meanwhile may have moved the offset.
            upload = self.upload(device, upload_id)
            if offset != upload.received:
                raise FileError("offset_mismatch", "The offset is not the confirmed offset.", upload.received)
            if upload.received < upload.byte_size and _free_bytes(self.originals) < self.free_space_reserve:
                raise FileError("insufficient_storage", "The server has too little free space.")
            try:
                fd = os.open(self.staging(account) / upload.id, os.O_WRONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                self._drop_upload(account, upload.id)
                raise FileError("upload_not_found", "The upload does not exist.") from None
            # Bytes past the confirmed offset are left over from an interrupted request.
            os.ftruncate(fd, upload.received)
            os.lseek(fd, upload.received, os.SEEK_SET)
        except BaseException:
            self._release(account, upload.id)
            raise
        return Append(self, account, upload, fd)

    def abandon(self, device: Device, upload_id: str) -> None:
        """Delete the device's upload and its staging file.

        Raises:
            FileError: ``upload_not_found``, ``upload_busy``.
        """
        upload = self.upload(device, upload_id)
        with self._claimed(device.account_id, upload.id):
            self._drop_upload(device.account_id, upload.id)

    def _drop_upload(self, account_id: str, upload_id: str) -> None:
        with write_connection(self.engine) as connection, connection.begin():
            connection.execute(delete(file_uploads).where(
                file_uploads.c.account_id == account_id, file_uploads.c.id == upload_id,
            ))
        (self.staging(account_id) / upload_id).unlink(missing_ok=True)

    def complete(self, device: Device, upload_id: str) -> StoredFile:
        """Verify a fully received upload and publish it, or hold the account's existing instance.

        Raises:
            FileError: ``upload_not_found``, ``upload_busy``, ``upload_incomplete`` (with the confirmed
                offset), ``hash_mismatch`` (the upload is deleted).
            DeviceRevoked: The device may no longer write; the upload is deleted.
        """
        account = device.account_id
        upload = self.upload(device, upload_id)
        with self._claimed(account, upload.id):
            upload = self.upload(device, upload_id)
            if upload.received != upload.byte_size:
                raise FileError("upload_incomplete", "The upload has not received all bytes.", upload.received)
            with self.engine.connect() as connection:
                state = connection.execute(select(file_instances.c.state).where(
                    file_instances.c.account_id == account, file_instances.c.id == upload.id,
                )).scalar_one_or_none()
            if state == "pending":
                # An earlier completion was interrupted: finish it if the verified file was moved already.
                if (self.files(account) / upload.id).exists():
                    return self._finish(account, upload)
                self._discard_instance(account, upload.id)
            staging = self.staging(account) / upload.id
            if not verify(staging, upload.sha256, upload.byte_size):
                self._drop_upload(account, upload.id)
                logger.warning("Upload refused", extra={"account": account, "device": device.id, "upload": upload.id})
                raise FileError("hash_mismatch", "The received bytes do not match the declared SHA-256 and size.")
            stored = self._adopt(account, upload)
            if stored is not None:
                return stored
            self._stage_publication(account, upload, staging)
            return self._finish(account, upload)

    def _adopt(self, account_id: str, upload: Upload) -> StoredFile | None:
        """Hold the account's existing instance instead of publishing a duplicate; ``None`` if it is gone."""
        try:
            with write_connection(self.engine) as connection, connection.begin():
                require_device(connection, account_id, upload.device_id)
                instance = published(connection, account_id, upload.sha256, lock=True)
                if instance is None:
                    return None
                hold(connection, account_id, instance.id, upload.device_id, _now())
                connection.execute(delete(file_uploads).where(
                    file_uploads.c.account_id == account_id, file_uploads.c.id == upload.id,
                ))
        except DeviceRevoked:
            self._drop_upload(account_id, upload.id)
            raise
        (self.staging(account_id) / upload.id).unlink(missing_ok=True)
        logger.info("Upload completed", extra={"account": account_id, "device": upload.device_id, "upload": upload.id})
        return StoredFile(upload.sha256, upload.byte_size)

    def _stage_publication(self, account_id: str, upload: Upload, staging: Path) -> None:
        """Record the instance as ``pending``, then move the verified file into place read-only."""
        with write_connection(self.engine) as connection, connection.begin():
            connection.execute(insert(file_instances).values(
                account_id=account_id, id=upload.id, sha256=upload.sha256, byte_size=upload.byte_size, state="pending",
                created_at=_text(_now()),
            ))
        fd = os.open(staging, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o400)
            os.fsync(fd)
        finally:
            os.close(fd)
        files = self.files(account_id)
        os.rename(staging, files / upload.id)
        _fsync_directory(files)
        _fsync_directory(staging.parent)

    def _finish(self, account_id: str, upload: Upload) -> StoredFile:
        """Publish the ``pending`` instance of ``upload`` and hold it for the device, in one transaction.

        If another upload published the same content first, that instance is held and this one is
        removed. A revoked device's upload and instance are removed.

        Raises:
            DeviceRevoked: The device may no longer write.
        """
        duplicate = False
        try:
            for attempt in range(2):
                try:
                    with write_connection(self.engine) as connection, connection.begin():
                        require_device(connection, account_id, upload.device_id)
                        winner = published(connection, account_id, upload.sha256, lock=True)
                        duplicate = winner is not None
                        if duplicate:
                            target = winner.id
                            connection.execute(delete(file_instances).where(
                                file_instances.c.account_id == account_id, file_instances.c.id == upload.id,
                                file_instances.c.state == "pending",
                            ))
                        else:
                            target = upload.id
                            connection.execute(update(file_instances).where(
                                file_instances.c.account_id == account_id, file_instances.c.id == upload.id,
                                file_instances.c.state == "pending",
                            ).values(state="published"))
                        hold(connection, account_id, target, upload.device_id, _now())
                        connection.execute(delete(file_uploads).where(
                            file_uploads.c.account_id == account_id, file_uploads.c.id == upload.id,
                        ))
                    break
                except IntegrityError:
                    # A concurrent upload of the same content committed first (PostgreSQL); hold that one.
                    if attempt:
                        raise
        except DeviceRevoked:
            self._discard_instance(account_id, upload.id)
            self._drop_upload(account_id, upload.id)
            raise
        if duplicate:
            self._unlink_file(account_id, upload.id)
        logger.info("Upload completed", extra={"account": account_id, "device": upload.device_id, "upload": upload.id})
        return StoredFile(upload.sha256, upload.byte_size)

    def _discard_instance(self, account_id: str, instance_id: str) -> None:
        """Remove a ``pending`` instance and its file (it has no references)."""
        with write_connection(self.engine) as connection, connection.begin():
            connection.execute(delete(file_instances).where(
                file_instances.c.account_id == account_id, file_instances.c.id == instance_id,
                file_instances.c.state == "pending",
            ))
        self._unlink_file(account_id, instance_id)

    def _unlink_file(self, account_id: str, instance_id: str) -> None:
        files = self.files(account_id)
        (files / instance_id).unlink(missing_ok=True)
        _fsync_directory(files)

    def recover(self) -> None:
        """Complete or discard publications a crash interrupted; run before serving.

        A ``pending`` instance whose upload still exists is published if its file was moved and
        verifies; if the move never happened, the upload stays open for a retry of ``complete``.
        Anything else is removed.
        """
        with self.engine.connect() as connection:
            pending = connection.execute(
                select(file_instances.c.account_id, file_instances.c.id).where(file_instances.c.state == "pending")
            ).all()
            uploads = {}
            for account_id, instance_id in pending:
                row = connection.execute(select(file_uploads).where(
                    file_uploads.c.account_id == account_id, file_uploads.c.id == instance_id,
                )).one_or_none()
                if row is not None:
                    uploads[account_id, instance_id] = Upload(
                        row.id, row.device_id, row.sha256, row.byte_size, row.received, row.expires_at,
                    )
        for account_id, instance_id in pending:
            upload = uploads.get((account_id, instance_id))
            final = self.files(account_id) / instance_id
            if upload is not None and final.exists() and verify(final, upload.sha256, upload.byte_size):
                try:
                    self._finish(account_id, upload)
                except DeviceRevoked:
                    pass
                continue
            self._discard_instance(account_id, instance_id)
            if upload is not None and not (self.staging(account_id) / instance_id).exists():
                self._drop_upload(account_id, instance_id)
            logger.warning("Interrupted publication discarded", extra={"account": account_id, "upload": instance_id})

    # Cleanup

    def cleanup(self) -> None:
        """Expire uploads and holds, release unreferenced instances and remove orphaned files.

        Every stage is its own short transaction followed by file operations, so an interruption at any
        point is finished by the next run. Uploads with a running request are left alone.
        """
        now = _now()
        stamp = _text(now)
        with self.engine.connect() as connection:
            expired = connection.execute(select(file_uploads.c.account_id, file_uploads.c.id).where(
                file_uploads.c.expires_at <= stamp,
            )).all()
        for account_id, upload_id in expired:
            try:
                self._claim(account_id, upload_id)
            except FileError:
                continue
            try:
                with write_connection(self.engine) as connection, connection.begin():
                    gone = connection.execute(delete(file_uploads).where(
                        file_uploads.c.account_id == account_id, file_uploads.c.id == upload_id,
                        file_uploads.c.expires_at <= stamp,
                    )).rowcount
                if gone:
                    (self.originals / account_id / "staging" / upload_id).unlink(missing_ok=True)
            finally:
                self._release(account_id, upload_id)
        with write_connection(self.engine) as connection, connection.begin():
            connection.execute(delete(file_references).where(
                file_references.c.holder_kind == "upload", file_references.c.expires_at <= stamp,
            ))
        self._release_unreferenced()
        self._sweep(now)

    def _release_unreferenced(self) -> None:
        referenced = exists().where(
            file_references.c.account_id == file_instances.c.account_id, file_references.c.instance_id == file_instances.c.id,
        )
        with self.engine.connect() as connection:
            candidates = connection.execute(select(file_instances.c.account_id, file_instances.c.id).where(
                file_instances.c.state == "published", ~referenced,
            )).all()
        for account_id, instance_id in candidates:
            with write_connection(self.engine) as connection, connection.begin():
                # Lock first, then count in a new statement: on PostgreSQL that sees every reference
                # committed by a writer that held the row before us.
                locked = connection.execute(select(file_instances.c.id).where(
                    file_instances.c.account_id == account_id, file_instances.c.id == instance_id,
                    file_instances.c.state == "published",
                ).with_for_update()).one_or_none()
                held = connection.execute(select(func.count()).select_from(file_references).where(
                    file_references.c.account_id == account_id, file_references.c.instance_id == instance_id,
                )).scalar_one()
                if locked is not None and not held:
                    connection.execute(update(file_instances).where(
                        file_instances.c.account_id == account_id, file_instances.c.id == instance_id,
                    ).values(state="releasing"))
        with self.engine.connect() as connection:
            releasing = connection.execute(select(file_instances.c.account_id, file_instances.c.id).where(
                file_instances.c.state == "releasing",
            )).all()
        for account_id, instance_id in releasing:
            self._unlink_file(account_id, instance_id)
            with write_connection(self.engine) as connection, connection.begin():
                connection.execute(delete(file_instances).where(
                    file_instances.c.account_id == account_id, file_instances.c.id == instance_id,
                    file_instances.c.state == "releasing",
                ))
            logger.info("Original released", extra={"account": account_id, "instance": instance_id})

    def _sweep(self, now: datetime) -> None:
        """Remove trees of deleted accounts and files that no row describes.

        Directories are listed before the rows are read: a file that exists then was described by a
        committed row, except a new staging file, which is protected by its age.
        """
        def names(directory: Path) -> list[str]:
            return sorted(os.listdir(directory)) if directory.is_dir() else []

        listed = {
            entry.name: (names(Path(entry.path, "staging")), names(Path(entry.path, "files")))
            for entry in os.scandir(self.originals) if UUID_TEXT.match(entry.name) and entry.is_dir(follow_symlinks=False)
        }
        if not listed:
            return
        with self.engine.connect() as connection:
            known = set(connection.execute(select(accounts.c.id)).scalars())
            uploads = {tuple(row) for row in connection.execute(select(file_uploads.c.account_id, file_uploads.c.id))}
            instances = {tuple(row) for row in connection.execute(select(file_instances.c.account_id, file_instances.c.id))}
        oldest = (now - STAGING_GRACE).timestamp()
        for account_id, (staged, stored) in listed.items():
            if account_id not in known:
                remove_account_files(self.paths, account_id)
                logger.info("Originals of a deleted account removed", extra={"account": account_id})
                continue
            for name in staged:
                path = self.originals / account_id / "staging" / name
                with self._lock:
                    busy = (account_id, name) in self._busy
                if (account_id, name) not in uploads and not busy:
                    try:
                        if path.lstat().st_mtime < oldest:
                            path.unlink()
                    except FileNotFoundError:
                        pass
            for name in stored:
                if (account_id, name) not in instances:
                    (self.originals / account_id / "files" / name).unlink(missing_ok=True)

    def maintain(self, stop: threading.Event, interval: float = CLEANUP_INTERVAL_SECONDS) -> None:
        """Run :meth:`cleanup` every ``interval`` seconds until ``stop`` is set; a failed run is logged and retried."""
        while not stop.wait(interval):
            try:
                self.cleanup()
            except Exception:
                logger.exception("File cleanup failed")

    # Downloads

    def open(self, account_id: str, sha256: str) -> tuple[int, StoredFile]:
        """Open the account's published original of ``sha256`` for reading.

        Returns:
            The open file descriptor (the caller closes it) and the file. It stays readable even if
            the instance is released while it is read.

        Raises:
            FileError: ``file_not_found``, also for another account's content; ``file_damaged`` if the
                stored file no longer has its size.
        """
        if not SHA256.match(sha256):
            raise FileError("file_not_found", "The file does not exist.")
        with self.engine.connect() as connection:
            instance = published(connection, account_id, sha256)
        if instance is None:
            raise FileError("file_not_found", "The file does not exist.")
        try:
            fd = os.open(self.originals / account_id / "files" / instance.id, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise FileError("file_not_found", "The file does not exist.") from None
        if os.fstat(fd).st_size != instance.byte_size:
            os.close(fd)
            logger.error("Stored original damaged", extra={"account": account_id, "instance": instance.id})
            raise FileError("file_damaged", "The stored file is damaged.")
        return fd, StoredFile(sha256, instance.byte_size)
