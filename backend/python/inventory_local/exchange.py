"""Read and write the v1 ZIP formats: inventory archives and full backups.

The inventory archive part ports ``exchange/archive-reader.ts`` and the ZIP
writing of ``export-service.ts``; the backup restore serves the qualification
command line.
"""

import errno
import hashlib
import os
import re
import secrets
import stat
import string
import struct
import time
import zlib
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO, Literal
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from pydantic import BaseModel, ConfigDict, Field

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.exchange import Manifest, invalid_archive, parse_manifest

from .attachments import UUID
from .database import Migration, connect, validate_schema


# Metadata processing bounds; attachment bodies and the ZIP itself are not limited.
MANIFEST_LIMIT = 64 * 1024 * 1024
ENTRY_LIMIT = 524_290
MAX_SAFE_INTEGER = 2**53 - 1
Size = Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ArchiveRecord(BaseModel):
    """Reject unexpected keys in the versioned exchange documents."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Content(ArchiveRecord):
    byte_size: Size
    sha256: Digest


class BackupContent(Content):
    path: Annotated[str, Field(pattern=rf"^(inventory\.db|attachments/{UUID}\.blob)$")]


class BackupManifest(ArchiveRecord):
    format: Literal["inventory-manager-backup"]
    version: Literal[1]
    id: Annotated[str, Field(pattern=rf"^{UUID}$")]
    created_at: str
    kind: Literal["manual", "automatic", "pre-restore"]
    files: list[BackupContent]


def zip_entries(archive: ZipFile) -> dict[str, ZipInfo]:
    """Index unique, unencrypted, regular ZIP entries without extracting user paths."""
    entries = archive.infolist()
    if len(entries) > ENTRY_LIMIT:
        raise ValueError("The archive contains too many entries.")
    by_name = {}
    for info in entries:
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (
            info.filename in by_name or info.orig_filename != info.filename or info.is_dir()
            or mode not in {0, stat.S_IFREG} or info.flag_bits & 1
            or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
        ):
            raise ValueError("Invalid or duplicate ZIP entry.")
        by_name[info.filename] = info
    return by_name


def read_manifest(archive: ZipFile, entries: dict[str, ZipInfo], name: str) -> bytes:
    """Read the ZIP manifest within the established metadata bound."""
    entry = entries.get(name)
    if entry is None or entry.file_size > MANIFEST_LIMIT:
        raise ValueError(f"Missing or oversized {name}.")
    return archive.read(entry)


def verify_content(source: BinaryIO, expected: Content, destination: BinaryIO | None = None) -> None:
    """Stream and check the entire original, optionally copying it to private staging."""
    digest, size = hashlib.sha256(), 0
    for block in iter(lambda: source.read(64 * 1024), b""):
        size += len(block)
        if size > expected.byte_size:
            raise ValueError("Archive content exceeds its declared size.")
        digest.update(block)
        if destination is not None:
            destination.write(block)
    if size != expected.byte_size or digest.hexdigest() != expected.sha256:
        raise ValueError("Archive content size or SHA-256 does not match its manifest.")


def require_entries(entries: dict[str, ZipInfo], manifest: str, expected: dict[str, Content]) -> None:
    """Require the ZIP directory to correspond exactly to the declared payloads."""
    if entries.keys() != {manifest, *expected} or any(
        entries[name].file_size != record.byte_size for name, record in expected.items()
    ):
        raise ValueError("ZIP contents do not match the manifest.")


def restore_backup(path: Path, root: Path, migrations: tuple[Migration, ...]) -> BackupManifest:
    """Restore a verified v1 backup into a new data directory under the caller's root lock."""
    destination = root / "data"
    if destination.exists() or destination.is_symlink():
        raise ValueError("Backup qualification requires a new data directory.")
    with TemporaryDirectory(prefix=".restore-", dir=root) as temporary:
        staged = Path(temporary) / "data"
        staged.mkdir(mode=0o700)
        with ZipFile(path) as archive:
            entries = zip_entries(archive)
            manifest = BackupManifest.model_validate_json(read_manifest(archive, entries, "backup.json"))
            expected = {file.path: file for file in manifest.files}
            if len(expected) != len(manifest.files) or "inventory.db" not in expected:
                raise ValueError("Backup files must be unique and include inventory.db.")
            require_entries(entries, "backup.json", expected)
            for name, file in expected.items():
                target = staged / name
                target.parent.mkdir(exist_ok=True, mode=0o700)
                with archive.open(entries[name]) as source, target.open("xb") as output:
                    verify_content(source, file, output)
        with closing(connect(staged / "inventory.db")) as db:
            validate_schema(db, migrations)
            active_files = {
                f"attachments/{file_id}.blob": (size, digest)
                for file_id, size, digest in db.execute(
                    "SELECT id, byte_size, sha256 FROM inventory_attachments WHERE deleted_at IS NULL"
                )
            }
        if active_files != {
            name: (file.byte_size, file.sha256) for name, file in expected.items()
            if name != "inventory.db"
        }:
            raise ValueError("Backup database and managed originals disagree.")
        staged.rename(destination)
        return manifest


# Inventory archives.
MANIFEST_NAME = "inventory.json"
ENTRY_NAME = re.compile(r"attachments/[a-zA-Z0-9_-]{1,128}")
DAMAGED = "The ZIP archive is damaged or uses an unsupported layout or compression method."
VERIFICATION_FAILED = "An archive entry failed its size, CRC or SHA-256 verification."
# Storage failures stay distinguishable from invalid archive input.
STORAGE_ERRORS = {errno.EACCES, errno.EPERM, errno.ENOSPC, errno.EIO, errno.EMFILE, errno.ENFILE, errno.EROFS}
WORKSPACE_LETTERS = string.ascii_letters + string.digits
BLOCK = 64 * 1024
ZIP_FILE_MODE = (stat.S_IFREG | 0o600) << 16


class _Damaged(Exception):
    """The ZIP layout cannot be decoded, like a ``yauzl`` decoding error."""


def private_workspace(parent: Path, prefix: str) -> Path:
    """Create ``<prefix>-XXXXXX`` like ``mkdtemp``, so either backend recognizes stale leftovers."""
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    while True:
        path = parent / f"{prefix}-{''.join(secrets.choice(WORKSPACE_LETTERS) for _ in range(6))}"
        try:
            path.mkdir(mode=0o700)
            return path
        except FileExistsError:
            continue


def create_private(path: Path) -> BinaryIO:
    """Create a new private file for writing; an existing entry is an error."""
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb")


def finish(file: BinaryIO) -> None:
    """Make written bytes durable before they are published or reported complete."""
    file.flush()
    os.fsync(file.fileno())


def _entry_checks(info: ZipInfo, names: dict[str, ZipInfo]) -> None:
    """Apply the per-entry rules of ``validateArchive`` in their reference order."""
    name = info.orig_filename
    # yauzl's strict file names reject these before the archive rules see the entry.
    if "\\" in name or name.startswith("/") or re.match(r"[a-zA-Z]:", name) or ".." in name.split("/"):
        raise _Damaged
    if name in names:
        raise invalid_archive("Duplicate archive entry names are not allowed.")
    directory = name == "attachments/"
    if not (name == MANIFEST_NAME or directory or ENTRY_NAME.fullmatch(name)):
        raise invalid_archive("The archive contains an unexpected or unsafe entry path.")
    kind = (info.external_attr >> 16) & 0o170000
    if (
        info.flag_bits & 1 or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
        or kind not in {0, stat.S_IFDIR if directory else stat.S_IFREG}
        or (not directory and info.external_attr & 0x10)
        or max(info.compress_size, info.file_size, info.header_offset) > MAX_SAFE_INTEGER
        or (directory and info.file_size != 0)
    ):
        raise invalid_archive("Only unencrypted regular files using ZIP Store or Deflate are supported.")


def _read_entry(
    archive: BinaryIO, info: ZipInfo, sink: Callable[[bytes], None], expected: tuple[int, str] | None = None,
) -> None:
    """Stream one entry from its local header with size, CRC and optional SHA-256 checks.

    Decoding problems, including more or fewer bytes than the central directory
    declares, are layout errors; a mismatching CRC or digest is a verification failure.
    """
    archive.seek(info.header_offset)
    header = archive.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise _Damaged
    name_length, extra_length = struct.unpack("<HH", header[26:30])
    archive.seek(info.header_offset + 30 + name_length + extra_length)
    if info.compress_type == ZIP_STORED and info.compress_size != info.file_size:
        raise _Damaged
    inflate = zlib.decompressobj(-15) if info.compress_type == ZIP_DEFLATED else None
    size, crc, digest = 0, 0, hashlib.sha256()

    def accept(data: bytes) -> None:
        nonlocal size, crc
        size += len(data)
        if size > info.file_size:
            raise _Damaged
        crc = zlib.crc32(data, crc)
        digest.update(data)
        sink(data)

    remaining = info.compress_size
    while remaining:
        block = archive.read(min(BLOCK, remaining))
        if not block:
            raise _Damaged
        remaining -= len(block)
        if inflate is None:
            accept(block)
            continue
        data = inflate.decompress(block, BLOCK)
        while data:
            accept(data)
            data = inflate.decompress(inflate.unconsumed_tail, BLOCK) if inflate.unconsumed_tail else b""
    if inflate is not None:
        accept(inflate.flush())
        if not inflate.eof:
            raise _Damaged
    if size != info.file_size:
        raise _Damaged
    if crc != info.CRC or (expected is not None and (size, digest.hexdigest()) != expected):
        raise invalid_archive(VERIFICATION_FAILED)


def _decode_manifest(content: bytes) -> object:
    try:
        # TextDecoder drops one leading byte order mark.
        return json_values.loads(content.decode("utf-8").removeprefix("﻿"))
    except ValueError as error:
        raise invalid_archive("inventory.json is not valid UTF-8 JSON.") from error


def _validate_open_archive(archive: BinaryIO, workspace: Path) -> tuple[Manifest, dict[str, Path]]:
    try:
        infos = ZipFile(archive).infolist()
    except (BadZipFile, ValueError, EOFError, struct.error) as error:
        raise _Damaged from error
    if len(infos) > ENTRY_LIMIT:
        raise invalid_archive("The archive exceeds the entry-count processing bound.")
    entries: dict[str, ZipInfo] = {}
    for info in infos:
        _entry_checks(info, entries)
        entries[info.orig_filename] = info
    manifest_entry = entries.get(MANIFEST_NAME)
    if manifest_entry is None or manifest_entry.file_size > MANIFEST_LIMIT:
        raise invalid_archive("The archive needs one inventory.json within the 64 MiB metadata processing bound.")
    content = bytearray()
    _read_entry(archive, manifest_entry, content.extend)
    parsed = _decode_manifest(bytes(content))
    if isinstance(parsed, dict) and parsed.get("format") == "inventory-manager" and "version" in parsed and (
        parsed["version"] != 1 or isinstance(parsed["version"], bool)
    ):
        raise DomainError("unsupported_inventory_archive_version", "This inventory archive version is not supported.")
    manifest = parse_manifest(parsed)
    if sum(file["byte_size"] for file in manifest["attachments"]) > MAX_SAFE_INTEGER:
        raise invalid_archive("The total attachment size cannot be represented safely.")
    expected = {MANIFEST_NAME, *(f"attachments/{file['key']}" for file in manifest["attachments"])}
    if (entries.keys() - {"attachments/"}) != expected:
        raise invalid_archive("The archive files do not match the inventory manifest.")
    files: dict[str, Path] = {}
    for index, file in enumerate(manifest["attachments"]):
        entry = entries[f"attachments/{file['key']}"]
        if entry.file_size != file["byte_size"]:
            raise invalid_archive("An attachment size does not match the manifest.")
        staged = workspace / f"file-{index}"
        with create_private(staged) as output:
            _read_entry(archive, entry, output.write, (file["byte_size"], file["sha256"]))
            finish(output)
        files[file["key"]] = staged
    return manifest, files


def validate_archive(path: Path, workspace: Path) -> tuple[Manifest, dict[str, Path]]:
    """Validate a privately copied v1 inventory archive and stage its originals.

    Args:
        path: The private copy, never a user-supplied path.
        workspace: Private staging directory for ``file-<index>`` copies.

    Returns:
        The validated manifest and the staged file of each archive file key.

    Raises:
        DomainError: ``invalid_inventory_archive`` or ``unsupported_inventory_archive_version``.
        OSError: Storage failures such as a full disk or missing permissions.
    """
    try:
        with path.open("rb") as archive:
            return _validate_open_archive(archive, workspace)
    except DomainError:
        raise
    except OSError as error:
        if error.errno in STORAGE_ERRORS:
            raise
        raise invalid_archive(DAMAGED) from error
    except Exception as error:
        raise invalid_archive(DAMAGED) from error


def inspect_archive(path: Path) -> Manifest:
    """Validate a v1 inventory archive, including each original, without keeping copies."""
    with TemporaryDirectory(prefix="inspect-") as workspace:
        return validate_archive(path, Path(workspace))[0]


def write_archive(
    path: Path, manifest: Manifest, originals: Iterable[Callable[[], BinaryIO]],
) -> None:
    """Write a completed v1 ZIP; each original is verified against its manifest entry.

    Args:
        originals: Openers of the managed files in manifest attachment order.

    Raises:
        DomainError: ``inventory_export_unavailable`` for an original that fails verification.
        FileExistsError: ``path`` already exists.
    """
    stamp = time.localtime()[:6]

    def entry(name: str, size: int) -> ZipInfo:
        info = ZipInfo(name, date_time=stamp)
        info.compress_type, info.create_system, info.external_attr, info.file_size = ZIP_DEFLATED, 3, ZIP_FILE_MODE, size
        return info

    content = (json_values.dumps_indented(manifest) + "\n").encode()
    with create_private(path) as output:
        with ZipFile(output, "w") as archive:
            archive.writestr(entry(MANIFEST_NAME, len(content)), content)
            for file, opener in zip(manifest["attachments"], originals, strict=True):
                digest, size = hashlib.sha256(), 0
                with opener() as source, archive.open(entry(f"attachments/{file['key']}", file["byte_size"]), "w") as target:
                    for block in iter(lambda: source.read(BLOCK), b""):
                        size += len(block)
                        digest.update(block)
                        target.write(block)
                if (size, digest.hexdigest()) != (file["byte_size"], file["sha256"]):
                    raise DomainError(
                        "inventory_export_unavailable",
                        "An attachment failed its saved size or checksum verification.",
                    )
        finish(output)
