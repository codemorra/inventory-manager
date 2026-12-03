"""Verify and write the v1 ZIP formats on isolated Local qualification copies."""

import hashlib
import re
import stat
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, BinaryIO, Literal
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from pydantic import BaseModel, ConfigDict, Field

from .attachments import MEDIA_TYPE, UUID, open_blob, valid_filename
from .database import Migration, connect, validate_schema
from .persistence import InventoryStore, fields, inventory, item_response, item_rows


MANIFEST_LIMIT = 64 * 1024 * 1024
ENTRY_LIMIT = 524_290
Size = Annotated[int, Field(ge=0, le=2**53 - 1)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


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


class ArchiveInventory(ArchiveRecord):
    name: str
    description: str | None


class ArchiveOption(ArchiveRecord):
    key: Key
    available: bool
    name: str | None


class ArchiveField(ArchiveRecord):
    key: Key
    name: str
    field_type: str
    max_length: int | None
    is_required: bool
    is_sortable: bool
    reuse_deleted_ids: bool
    last_assigned_id: Size
    options: list[ArchiveOption]


class ArchiveCell(ArchiveRecord):
    field: Key
    value: Any


class ArchiveRow(ArchiveRecord):
    key: Key
    values: list[ArchiveCell]


class ArchiveFile(Content):
    key: Key
    field: Key
    item: Key
    filename: str
    media_type: str


class InventoryManifest(ArchiveRecord):
    format: Literal["inventory-manager"]
    version: Literal[1]
    inventory: ArchiveInventory
    fields: list[ArchiveField]
    items: list[ArchiveRow]
    attachments: list[ArchiveFile]

    def validate_references(self) -> None:
        """Check field, option and file ownership without revalidating historical user input."""
        definitions = {field.key: field for field in self.fields}
        files = {file.key: file for file in self.attachments}
        if (
            len(definitions) != len(self.fields) or len(files) != len(self.attachments)
            or len({row.key for row in self.items}) != len(self.items)
        ):
            raise ValueError("Archive identities must be unique.")
        option_keys = set()
        for field in self.fields:
            for option in field.options:
                if option.key in option_keys or option.available != (option.name is not None):
                    raise ValueError("Invalid archive option.")
                option_keys.add(option.key)
        retained = set()
        for row in self.items:
            if len({cell.field for cell in row.values}) != len(row.values):
                raise ValueError("Archive row contains duplicate cells.")
            for cell in row.values:
                field = definitions.get(cell.field)
                if field is None:
                    raise ValueError("Archive cell refers to an unknown field.")
                if field.field_type in {"select", "multiselect"}:
                    choices = {option.key for option in field.options}
                    values = cell.value if field.field_type == "multiselect" else [cell.value]
                    if not isinstance(values, list) or not all(
                        isinstance(value, str) and value in choices for value in values
                    ):
                        raise ValueError("Archive selection refers to an unknown option.")
                if field.field_type == "attachment":
                    if not isinstance(cell.value, list):
                        raise ValueError("Archive file references must be a list.")
                    for key in cell.value:
                        if not isinstance(key, str) or key in retained or key not in files:
                            raise ValueError("Archive file reference is missing or repeated.")
                        file = files[key]
                        if file.item != row.key or file.field != field.key:
                            raise ValueError("Archive attachment owners do not match its cell.")
                        retained.add(key)
        if retained != files.keys() or any(
            not valid_filename(file.filename) or not re.fullmatch(MEDIA_TYPE, file.media_type)
            for file in self.attachments
        ):
            raise ValueError("Archive contains unreferenced files or invalid file metadata.")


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


def inspect_archive(path: Path) -> InventoryManifest:
    """Validate a v1 inventory archive, including each managed original."""
    with ZipFile(path) as archive:
        entries = zip_entries(archive)
        manifest = InventoryManifest.model_validate_json(read_manifest(archive, entries, "inventory.json"))
        manifest.validate_references()
        originals = {f"attachments/{file.key}": file for file in manifest.attachments}
        require_entries(entries, "inventory.json", originals)
        for name, file in originals.items():
            with archive.open(entries[name]) as source:
                verify_content(source, file)
        return manifest


def export_snapshot(store: InventoryStore, inventory_id: str) -> tuple[InventoryManifest, list[str]]:
    """Project a consistent SQLite inventory into the v1 manifest and private file IDs."""
    with store.transaction() as db:
        source = inventory(db, inventory_id)
        field_rows = fields(db, inventory_id)
        field_keys = {field["id"]: f"f{index}" for index, field in enumerate(field_rows, 1)}
        known_options = {}
        option_keys = {}
        for field in field_rows:
            choices = db.exec_driver_sql(
                """SELECT id, name, deleted_at FROM inventory_field_options
                WHERE field_id = ? ORDER BY position, id""", (field["id"],),
            ).mappings().all()
            for choice in choices:
                option_keys[choice["id"]] = f"o{len(option_keys) + 1}"
            known_options[field["id"]] = choices
        metadata = {
            row["id"]: row for row in db.exec_driver_sql(
                """SELECT id, field_id, item_id, filename, media_type, byte_size, sha256
                FROM inventory_attachments WHERE inventory_id = ? AND deleted_at IS NULL
                AND storage_purged = 0""", (inventory_id,),
            ).mappings()
        }
        rows, attachments, sources, selected = [], [], [], set()
        definitions = {field["id"]: field for field in field_rows}
        for index, row in enumerate(item_rows(db, inventory_id), 1):
            item_key, values = f"i{index}", []
            for cell in item_response(db, row)["values"]:
                field_id, value = cell["field_id"], cell["value"]
                field_key = field_keys[field_id]
                field_type = definitions[field_id]["field_type"]
                if field_type == "select":
                    selected.add(value)
                    value = option_keys[value]
                elif field_type == "multiselect":
                    selected.update(value)
                    value = [option_keys[choice] for choice in value]
                elif field_type == "attachment":
                    keys = []
                    for file_id in value:
                        file = metadata[file_id]
                        if file["item_id"] != row["id"] or file["field_id"] != field_id or file_id in sources:
                            raise ValueError("Database attachment ownership is inconsistent.")
                        key = f"a{len(attachments) + 1}"
                        keys.append(key)
                        sources.append(file_id)
                        attachments.append(ArchiveFile(
                            key=key, field=field_key, item=item_key, filename=file["filename"],
                            media_type=file["media_type"], byte_size=file["byte_size"], sha256=file["sha256"],
                        ))
                    value = keys
                values.append(ArchiveCell(field=field_key, value=value))
            rows.append(ArchiveRow(key=item_key, values=values))
        markers = ("name", "field_type", "max_length", "is_required", "is_sortable", "reuse_deleted_ids")
        counters = dict(db.exec_driver_sql(
            "SELECT id, last_assigned_id FROM inventory_fields WHERE inventory_id = ?", (inventory_id,)
        ).all())
        manifest = InventoryManifest(
            format="inventory-manager", version=1,
            inventory=ArchiveInventory(name=source["name"], description=source["description"]),
            fields=[
                ArchiveField(
                    key=field_keys[field["id"]], last_assigned_id=counters[field["id"]],
                    options=[
                        ArchiveOption(
                            key=option_keys[choice["id"]], available=choice["deleted_at"] is None,
                            name=choice["name"] if choice["deleted_at"] is None else None,
                        )
                        for choice in known_options[field["id"]]
                        if choice["deleted_at"] is None or choice["id"] in selected
                    ],
                    **{name: field[name] for name in markers},
                )
                for field in field_rows
            ], items=rows, attachments=attachments,
        )
    manifest.validate_references()
    return manifest, sources


def export_archive(root: Path, inventory_id: str, output: Path) -> InventoryManifest:
    """Create a v1 ZIP with the qualified inventory and hash-checked originals."""
    manifest, sources = export_snapshot(InventoryStore(root / "data" / "inventory.db"), inventory_id)
    originals = root / "data" / "attachments"
    with output.open("xb") as target:
        try:
            with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr("inventory.json", manifest.model_dump_json())
                for file, file_id in zip(manifest.attachments, sources, strict=True):
                    with (
                        open_blob(originals, file_id, file.byte_size) as source,
                        archive.open(f"attachments/{file.key}", "w", force_zip64=True) as entry,
                    ):
                        verify_content(source, file, entry)
        except BaseException:
            target.close()
            output.unlink()
            raise
    return manifest
