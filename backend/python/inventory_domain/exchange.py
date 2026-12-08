"""The portable inventory snapshot of archive format v1.

Port of ``exchange/manifest.ts``, ``snapshot.ts``, ``table.ts`` and
``materialize.ts``. Archive keys (``f1``, ``o1``, ``i1``, ``a1``) replace every
local identity; manifests are plain JSON objects.
"""

import hashlib
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from .attachments import valid_filename, valid_media_type
from .cells import CellInput, validate_values
from .errors import DomainError, InputError
from .identity import new_id, timestamp
from .inventories import InventoryCreate, create_inventory, require_inventory
from .json_values import MAX_SAFE_INTEGER, JSONValue, number_text
from .ports import Transaction
from .records import FIELD_TYPES, Attachment, Field, Inventory, Option
from .templates import parse_template_field
from .validation import name_value

KEY = re.compile(r"[a-zA-Z0-9_-]{1,128}")
SHA256 = re.compile(r"[a-f0-9]{64}")
MANIFEST_KEYS = {"format", "version", "inventory", "fields", "items", "attachments"}
FIELD_KEYS = {
    "key", "name", "field_type", "max_length", "is_required", "is_sortable", "reuse_deleted_ids",
    "last_assigned_id", "options",
}
FILE_KEYS = {"key", "field", "item", "filename", "media_type", "byte_size", "sha256"}
RESERVED_NAME = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE | re.ASCII)
UNSAFE_LETTER = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')

type Manifest = dict[str, JSONValue]
type TableFormat = Literal["csv", "markdown"]


def invalid_archive(message: str) -> DomainError:
    """Report invalid archive input without local paths or decoder internals."""
    return DomainError("invalid_inventory_archive", message)


class _Invalid(Exception):
    """A manifest rule failed; every failure is reported with one message."""


def _require(condition: bool) -> None:
    if not condition:
        raise _Invalid


def _strict(value: object, keys: set[str], optional: frozenset[str] = frozenset()) -> dict:
    _require(isinstance(value, dict) and value.keys() <= keys and keys - optional <= value.keys())
    return value


def _list(value: object) -> list:
    _require(isinstance(value, list))
    return value


def _key(value: object) -> str:
    _require(isinstance(value, str) and KEY.fullmatch(value) is not None)
    return value


def _boolean(value: object) -> bool:
    _require(isinstance(value, bool))
    return value


def _integer(value: object, minimum: int, maximum: int) -> int:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        and float(value).is_integer() and minimum <= value <= maximum
    )
    return int(value)


def _safe_integer(value: object) -> int:
    return _integer(value, 0, MAX_SAFE_INTEGER)


def _option(value: object) -> dict:
    _require(isinstance(value, dict) and isinstance(value.get("available"), bool))
    data = _strict(value, {"key", "available", "name"})
    if data["available"]:
        return {"key": _key(data["key"]), "available": True, "name": name_value(data["name"])}
    _require(data["name"] is None)
    return {"key": _key(data["key"]), "available": False, "name": None}


def _field(value: object) -> dict:
    data = _strict(value, FIELD_KEYS)
    _require(data["field_type"] in FIELD_TYPES)
    return {
        "key": _key(data["key"]),
        "name": name_value(data["name"]),
        "field_type": data["field_type"],
        "max_length": None if data["max_length"] is None else _integer(data["max_length"], 1, 1000),
        "is_required": _boolean(data["is_required"]),
        "is_sortable": _boolean(data["is_sortable"]),
        "reuse_deleted_ids": _boolean(data["reuse_deleted_ids"]),
        "last_assigned_id": _safe_integer(data["last_assigned_id"]),
        "options": [_option(option) for option in _list(data["options"])],
    }


def _item(value: object) -> dict:
    data = _strict(value, {"key", "values"})
    cells = []
    for cell in _list(data["values"]):
        cell = _strict(cell, {"field", "value"})
        cells.append({"field": _key(cell["field"]), "value": cell["value"]})
    return {"key": _key(data["key"]), "values": cells}


def _file(value: object) -> dict:
    data = _strict(value, FILE_KEYS)
    _require(
        isinstance(data["filename"], str) and valid_filename(data["filename"])
        and isinstance(data["media_type"], str) and valid_media_type(data["media_type"])
        and isinstance(data["sha256"], str) and SHA256.fullmatch(data["sha256"]) is not None
    )
    return {
        "filename": data["filename"], "media_type": data["media_type"], "key": _key(data["key"]),
        "field": _key(data["field"]), "item": _key(data["item"]),
        "byte_size": _safe_integer(data["byte_size"]), "sha256": data["sha256"],
    }


def _shape(value: object) -> Manifest:
    """Check the versioned structure like ``manifestShape``, normalizing names."""
    data = _strict(value, MANIFEST_KEYS)
    _require(data["format"] == "inventory-manager" and _integer(data["version"], 1, 1) == 1)
    inventory = _strict(data["inventory"], {"name", "description"}, frozenset({"description"}))
    description = inventory.get("description")
    _require(description is None or isinstance(description, str))
    return {
        "format": "inventory-manager",
        "version": 1,
        "inventory": {"name": name_value(inventory["name"]), "description": description},
        "fields": [_field(field) for field in _list(data["fields"])],
        "items": [_item(item) for item in _list(data["items"])],
        "attachments": [_file(file) for file in _list(data["attachments"])],
    }


def _unique(keys: list[str]) -> None:
    _require(len(set(keys)) == len(keys))


def _snapshot_rules(data: Manifest) -> None:
    """Check references and saved-state exceptions like ``validateSnapshot``."""
    _unique([field["key"] for field in data["fields"]])
    _unique([item["key"] for item in data["items"]])
    _unique([file["key"] for file in data["attachments"]])
    _unique([option["key"] for field in data["fields"] for option in field["options"]])
    files = {file["key"]: file for file in data["attachments"]}
    definitions = {field["key"]: field for field in data["fields"]}
    # Required fields may have been introduced after a saved item was created.
    stamp = ""
    fields = [
        Field(
            id=field["key"], inventory_id="", name=field["name"], field_type=field["field_type"],
            max_length=field["max_length"], is_required=False, is_sortable=False, reuse_deleted_ids=False,
            last_assigned_id=0, position=0, created_at=stamp, updated_at=stamp,
            options=tuple(
                Option(id=option["key"], field_id=field["key"], name="", position=0, created_at=stamp, updated_at=stamp)
                for option in field["options"]
            ),
        )
        for field in data["fields"] if field["field_type"] != "id"
    ]
    for field in data["fields"]:
        try:
            parse_template_field({
                "name": field["name"], "field_type": field["field_type"], "max_length": field["max_length"],
                "is_required": field["is_required"], "is_sortable": field["is_sortable"],
                "reuse_deleted_ids": field["reuse_deleted_ids"],
                "options": [{"name": option["name"]} for option in field["options"] if option["available"]],
            })
        except InputError as error:
            raise _Invalid from error
        _require(field["field_type"] == "id" or field["last_assigned_id"] == 0)
        _require(field["field_type"] in {"select", "multiselect"} or not field["options"])
    used_files: set[str] = set()
    used_options: set[str] = set()
    numbers: dict[str, set[int]] = {}
    for item in data["items"]:
        _unique([cell["field"] for cell in item["values"]])
        try:
            validate_values([
                CellInput(cell["field"], cell["value"]) for cell in item["values"]
                if definitions.get(cell["field"], {}).get("field_type") != "id"
            ], fields)
        except DomainError as error:
            raise _Invalid from error
        for cell in item["values"]:
            field = definitions.get(cell["field"])
            if field is None:
                continue
            value = cell["value"]
            if field["field_type"] == "id":
                occupied = numbers.setdefault(field["key"], set())
                _require(
                    isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                    and float(value).is_integer() and 1 <= value <= min(field["last_assigned_id"], MAX_SAFE_INTEGER)
                    and value not in occupied
                )
                occupied.add(value)
            if field["field_type"] in {"select", "multiselect"}:
                used_options.update(entry for entry in (value if isinstance(value, list) else [value])
                                    if isinstance(entry, str))
            if field["field_type"] == "attachment" and isinstance(value, list):
                for key in value:
                    file = files.get(key) if isinstance(key, str) else None
                    _require(
                        file is not None and file["field"] == field["key"] and file["item"] == item["key"]
                        and key not in used_files
                    )
                    used_files.add(key)
        present = {cell["field"] for cell in item["values"]}
        _require(all(field["key"] in present for field in data["fields"] if field["field_type"] == "id"))
    _require(files.keys() <= used_files)
    _require(all(
        option["available"] or option["key"] in used_options
        for field in data["fields"] for option in field["options"]
    ))


def parse_manifest(value: object) -> Manifest:
    """Validate a decoded ``inventory.json`` like ``inventoryManifestSchema``.

    Returns:
        The manifest with trimmed names and an explicit inventory description.

    Raises:
        DomainError: ``invalid_inventory_archive`` for any structural or reference error.
    """
    try:
        manifest = _shape(value)
        _snapshot_rules(manifest)
    except (_Invalid, InputError) as error:
        raise invalid_archive("The inventory manifest contains invalid fields, values or references.") from error
    return manifest


def archive_filename(name: str) -> str:
    """Derive a portable ``.zip`` download name; inventory names are never filesystem paths."""
    base = "".join("_" if UNSAFE_LETTER.match(letter) else letter for letter in name[:100])
    base = re.sub(r"^[. ]+|[. ]+\Z", "", base)
    if RESERVED_NAME.match(base):
        base = f"_{base}"
    return f"{base or 'inventory'}.zip"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One coherent export read.

    ``sources`` are the managed files in manifest order; ``fingerprint``
    detects any change to the exported state between two reads.
    """

    manifest: Manifest
    sources: tuple[Attachment, ...]
    omitted_attachment_fields: int
    fingerprint: str


def _unavailable() -> DomainError:
    return DomainError("inventory_export_unavailable", "The saved inventory contains unavailable or inconsistent data.")


def read_snapshot(tx: Transaction, inventory_id: str, include_attachments: bool = True) -> Snapshot:
    """Project an active inventory into a validated v1 manifest within the caller's read.

    Args:
        include_attachments: Table exports omit attachment fields and never read file metadata.

    Raises:
        DomainError: ``inventory_not_found``, or ``inventory_export_unavailable`` for
            stored data that cannot form a valid archive.
    """
    inventory = require_inventory(tx, inventory_id)
    every_field = tx.fields.list(inventory_id)
    omitted = {field.id for field in every_field if not include_attachments and field.field_type == "attachment"}
    fields = [field for field in every_field if field.id not in omitted]
    items = tx.items.list(inventory_id)
    history = tx.options.history(inventory_id)
    files = {file.id: file for file in tx.attachments.for_inventory(inventory_id)} if include_attachments else {}
    field_keys = {field.id: f"f{index}" for index, field in enumerate(fields, 1)}
    ordered = [option for field in fields for option, _ in history if option.field_id == field.id]
    option_keys = {option.id: f"o{index}" for index, option in enumerate(ordered, 1)}
    options = {option.id: option for option, _ in history}
    definitions = {field.id: field for field in fields}
    selected: set[str] = set()
    attachments: list[dict] = []
    sources: list[Attachment] = []

    def option_key(field: Field, option_id: object) -> str:
        if not isinstance(option_id, str) or option_id not in options or options[option_id].field_id != field.id:
            raise _unavailable()
        selected.add(option_id)
        return option_keys[option_id]

    def file_key(field: Field, item_id: str, item_key: str, file_id: object) -> str:
        if not isinstance(file_id, str) or any(source.id == file_id for source in sources):
            raise _unavailable()
        file = files.get(file_id)
        if file is None or file.field_id != field.id or file.item_id != item_id or not file.sha256:
            raise _unavailable()
        key = f"a{len(attachments) + 1}"
        sources.append(file)
        attachments.append({
            "key": key, "field": field_keys[field.id], "item": item_key, "filename": file.filename,
            "media_type": file.media_type, "byte_size": file.byte_size, "sha256": file.sha256,
        })
        return key

    rows = []
    for index, item in enumerate(items, 1):
        item_key = f"i{index}"
        cells = []
        for cell in item.values:
            if cell.field_id in omitted:
                continue
            field = definitions.get(cell.field_id)
            if field is None:
                raise _unavailable()
            value = cell.value
            if field.field_type == "select":
                value = option_key(field, value)
            elif field.field_type == "multiselect":
                if not isinstance(value, list):
                    raise _unavailable()
                value = [option_key(field, entry) for entry in value]
            elif field.field_type == "attachment":
                if not isinstance(value, list):
                    raise _unavailable()
                value = [file_key(field, item.id, item_key, entry) for entry in value]
            cells.append({"field": field_keys[field.id], "value": value})
        rows.append({"key": item_key, "values": cells})
    kept = [(option, available) for option, available in history if available or option.id in selected]
    manifest = {
        "format": "inventory-manager",
        "version": 1,
        "inventory": {"name": inventory.name, "description": inventory.description},
        "fields": [
            {
                "key": field_keys[field.id], "name": field.name, "field_type": field.field_type,
                "max_length": field.max_length, "is_required": field.is_required,
                "is_sortable": field.is_sortable, "reuse_deleted_ids": field.reuse_deleted_ids,
                "last_assigned_id": field.last_assigned_id,
                "options": [
                    {"key": option_keys[option.id], "available": True, "name": option.name} if available
                    else {"key": option_keys[option.id], "available": False, "name": None}
                    for option, available in kept if option.field_id == field.id
                ],
            }
            for field in fields
        ],
        "items": rows,
        "attachments": attachments,
    }
    try:
        manifest = parse_manifest(manifest)
    except DomainError as error:
        raise _unavailable() from error
    state = repr((inventory, fields, items, sources, kept))
    return Snapshot(manifest, tuple(sources), len(omitted), hashlib.sha256(state.encode("utf-8", "surrogatepass")).hexdigest())


def _cell_text(field: dict, value: object) -> str:
    """Flatten a saved value like ``cellText``: readable options and links, JavaScript number text."""
    if field["field_type"] in {"select", "multiselect"}:
        names = {
            option["key"]: option["name"] if option["available"] else "[unavailable]"
            for option in field["options"]
        }
        return "; ".join(names[key] for key in (value if isinstance(value, list) else [value]))
    if field["field_type"] == "url":
        return f"{value['label']} ({value['url']})" if value.get("label") else value["url"]
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return number_text(value)
    return str(value)


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _markdown_cell(value: str) -> str:
    """Escape literal text for one pipe-table cell; line breaks become ``<br>``."""
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    value = re.sub(r"[\\`*_\[\]{}()|~!#]", lambda match: "\\" + match[0], value)
    return re.sub(r"\r\n|\r|\n", "<br>", value)


def table_export_lines(manifest: Manifest, table_format: TableFormat) -> Iterator[str]:
    """Yield the header and data lines of a CSV (quoted, CRLF) or aligned Markdown table.

    Args:
        manifest: A snapshot without attachment fields.
    """
    fields = manifest["fields"]

    def rows() -> Iterator[list[str]]:
        yield [field["name"] for field in fields]
        for item in manifest["items"]:
            values = {cell["field"]: cell["value"] for cell in item["values"]}
            yield [
                _cell_text(field, values[field["key"]]) if field["key"] in values else ""
                for field in fields
            ]

    if table_format == "csv":
        for cells in rows():
            yield ",".join('"' + cell.replace('"', '""') + '"' for cell in cells) + "\r\n"
        return
    widths = [3] * len(fields)
    for cells in rows():
        for index, cell in enumerate(cells):
            widths[index] = max(widths[index], _utf16_length(_markdown_cell(cell)))
    header = True
    for cells in rows():
        escaped = [_markdown_cell(cell) for cell in cells]
        yield "| " + " | ".join(
            cell + " " * (width - _utf16_length(cell)) for cell, width in zip(escaped, widths, strict=True)
        ) + " |\n"
        if header:
            yield "| " + " | ".join("-" * width for width in widths) + " |\n"
            header = False


def materialize_inventory(
    tx: Transaction, manifest: Manifest, metadata: InventoryCreate, file_ids: Mapping[str, str],
) -> Inventory:
    """Publish a validated snapshot as a new inventory within the caller's write transaction.

    Imported rows share the default position 0; descending creation times keep
    the archive order.

    Args:
        metadata: Validated name, description and optional destination group.
        file_ids: Archive file keys mapped to managed identities whose originals are already durable.

    Raises:
        DomainError: ``inventory_group_not_found``.
    """
    inventory = create_inventory(tx, metadata)
    stamp = timestamp()
    now = datetime.now(UTC)
    base = now.replace(microsecond=now.microsecond // 1000 * 1000)
    fields: dict[str, str] = {}
    options: dict[str, str] = {}
    items: dict[str, str] = {}
    for position, definition in enumerate(manifest["fields"]):
        field_id = new_id()
        fields[definition["key"]] = field_id
        tx.fields.create(Field(
            id=field_id, inventory_id=inventory.id, name=definition["name"], field_type=definition["field_type"],
            max_length=definition["max_length"], is_required=definition["is_required"],
            is_sortable=definition["is_sortable"], reuse_deleted_ids=definition["reuse_deleted_ids"],
            last_assigned_id=definition["last_assigned_id"], position=position, created_at=stamp, updated_at=stamp,
        ))
        for option_position, option in enumerate(definition["options"]):
            option_id = new_id()
            options[option["key"]] = option_id
            tx.options.create(
                Option(
                    id=option_id, field_id=field_id, name=option["name"] if option["available"] else "",
                    position=option_position, created_at=stamp, updated_at=stamp,
                ),
                deleted_at=None if option["available"] else stamp,
            )
    types = {field["key"]: field["field_type"] for field in manifest["fields"]}
    for index, item in enumerate(manifest["items"]):
        item_id = new_id()
        items[item["key"]] = item_id
        created = (base - timedelta(milliseconds=index)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        tx.items.import_row(inventory.id, item_id, created, stamp)
        for cell in item["values"]:
            value = cell["value"]
            match types[cell["field"]]:
                case "select":
                    value = options[value]
                case "multiselect":
                    value = [options[key] for key in value]
                case "attachment":
                    value = [file_ids[key] for key in value]
            tx.items.add_value(item_id, fields[cell["field"]], value, stamp)
    for file in manifest["attachments"]:
        tx.attachments.add(Attachment(
            id=file_ids[file["key"]], inventory_id=inventory.id, field_id=fields[file["field"]],
            item_id=items[file["item"]], filename=file["filename"], media_type=file["media_type"],
            byte_size=file["byte_size"], sha256=file["sha256"], created_at=stamp, updated_at=stamp,
        ))
    return require_inventory(tx, inventory.id)
