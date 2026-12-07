"""Structure-only inventory templates, ported from ``backend/src/templates``."""

from typing import NotRequired, TypedDict

from .errors import DomainError, InputError, Issue
from .fields import supports_options
from .identity import new_id, timestamp
from .inventories import InventoryCreate, create_inventory, inventory_create_members, require_inventory
from .json_values import MAX_SAFE_INTEGER
from .ports import Transaction
from .records import FIELD_TYPES, Field, FieldType, Inventory, Option, Template
from .validation import (
    UNDEFINED, Issues, Location, array_value, boolean_value, enum_value, integer_value, member, name_value,
    object_value, string_value, union_value,
)

# Large enough for any JSON array; template structures have no length limit.
UNBOUNDED = MAX_SAFE_INTEGER


class TemplateField(TypedDict):
    name: str
    field_type: FieldType
    max_length: int | None
    is_required: bool
    is_sortable: bool
    reuse_deleted_ids: bool
    options: list[dict[str, str]]


class TemplateCreate(TypedDict):
    name: str
    description: str | None
    fields: NotRequired[list[TemplateField]]
    source_inventory_id: NotRequired[str]
    expected_configuration_revision: NotRequired[int]


class TemplateUpdate(TypedDict, total=False):
    expected_revision: int
    name: str
    description: str | None
    fields: list[TemplateField]


class TemplateInstantiate(InventoryCreate):
    expected_revision: int
    field_indexes: NotRequired[list[int]]


def _revision(value: object, location: Location) -> int:
    """Validate a revision as a strict positive JSON integer."""
    return integer_value(value, 0, MAX_SAFE_INTEGER, location, coerce=False, exclusive_minimum=True)


def _option(value: object, location: Location) -> dict[str, str]:
    data = object_value(value, location)
    issues = Issues()
    option = {"name": issues.check(lambda: member(data, "name", name_value, location))}
    issues.reject_unknown(data, ("name",), location)
    issues.raise_any(option)
    return option


def parse_template_field(value: object, location: Location = ()) -> TemplateField:
    """Validate a stored or submitted field definition like ``templateFieldSchema``.

    Unlike new fields, snapshots keep empty or repeated option names. Text
    fields default to a maximum length of 255; other types store none.

    Raises:
        InputError: Invalid members or an inconsistent combination.
    """
    data = object_value(value, location)
    issues = Issues()
    field = {
        "name": issues.check(lambda: member(data, "name", name_value, location)),
        "field_type": issues.check(lambda: member(
            data, "field_type", lambda entry, at: enum_value(entry, FIELD_TYPES, at), location
        )),
        "max_length": issues.check(lambda: member(
            data, "max_length", lambda entry, at: integer_value(entry, 1, 1000, at, coerce=False), location,
            nullable=True, default=None,
        )),
        "is_required": issues.check(lambda: member(data, "is_required", boolean_value, location, default=False)),
        "is_sortable": issues.check(lambda: member(data, "is_sortable", boolean_value, location, default=True)),
        "reuse_deleted_ids": issues.check(
            lambda: member(data, "reuse_deleted_ids", boolean_value, location, default=False)
        ),
        "options": issues.check(lambda: member(
            data, "options", lambda entry, at: array_value(entry, _option, at, maximum=UNBOUNDED), location,
            default=[],
        )),
    }
    issues.reject_unknown(data, field, location)
    if not issues.aborted:
        if field["field_type"] != "text" and field["max_length"] is not None:
            issues.items.append(Issue(location, "value_error", "Only text fields can define a maximum length."))
        if field["field_type"] != "id" and field["reuse_deleted_ids"]:
            issues.items.append(Issue(location, "value_error", "Only ID fields can reuse deleted numbers."))
        if not supports_options(field["field_type"]) and field["options"]:
            issues.items.append(
                Issue(location, "value_error", "Only select and multiselect fields can define options.")
            )
    issues.raise_any(field)
    field["max_length"] = (field["max_length"] or 255) if field["field_type"] == "text" else None
    return field


def _template_fields(value: object, location: Location) -> list[TemplateField]:
    return array_value(value, parse_template_field, location, maximum=UNBOUNDED)


def _metadata(data: dict, issues: Issues) -> dict:
    return {
        "name": issues.check(lambda: member(data, "name", name_value)),
        "description": issues.check(lambda: member(data, "description", string_value, nullable=True, default=None)),
    }


def _explicit(value: object, location: Location) -> TemplateCreate:
    data = object_value(value, location)
    issues = Issues()
    template = {**_metadata(data, issues), "fields": issues.check(lambda: member(data, "fields", _template_fields))}
    issues.reject_unknown(data, template)
    issues.raise_any(template)
    return template


def _captured(value: object, location: Location) -> TemplateCreate:
    data = object_value(value, location)
    issues = Issues()
    template = {
        **_metadata(data, issues),
        "source_inventory_id": issues.check(lambda: member(
            data, "source_inventory_id", lambda entry, at: string_value(entry, at, min_length=1)
        )),
        "expected_configuration_revision": issues.check(
            lambda: member(data, "expected_configuration_revision", _revision)
        ),
    }
    issues.reject_unknown(data, template)
    issues.raise_any(template)
    return template


def parse_template_create(body: object) -> TemplateCreate:
    """Validate either explicit ``fields`` or a source inventory and its configuration revision.

    Raises:
        InputError: Neither alternative matches; reported like ``z.union``.
    """
    return union_value(body, (_explicit, _captured))


def parse_template_update(body: object) -> TemplateUpdate:
    """Validate a revision-checked replacement of metadata and, optionally, all fields.

    Raises:
        InputError: Invalid or unknown members.
    """
    data = object_value(body)
    issues = Issues()
    values = {
        "expected_revision": issues.check(lambda: member(data, "expected_revision", _revision)),
        "name": issues.check(lambda: member(data, "name", name_value, optional=True)),
        "description": issues.check(
            lambda: member(data, "description", string_value, nullable=True, optional=True)
        ),
        "fields": issues.check(lambda: member(data, "fields", _template_fields, optional=True)),
    }
    issues.reject_unknown(data, values)
    issues.raise_any()
    return {key: value for key, value in values.items() if value is not UNDEFINED}


def parse_template_revision(body: object) -> int:
    """Validate the ``{"expected_revision": …}`` body of a template deletion.

    Raises:
        InputError: Invalid or unknown members.
    """
    data = object_value(body)
    issues = Issues()
    revision = issues.check(lambda: member(data, "expected_revision", _revision))
    issues.reject_unknown(data, ("expected_revision",))
    issues.raise_any()
    return revision


def _field_indexes(value: object, location: Location) -> list[int]:
    """Validate distinct indexes; like Zod, uniqueness is also checked after non-aborting issues."""
    issues: list[Issue] = []
    try:
        indexes = array_value(
            value, lambda entry, at: integer_value(entry, 0, MAX_SAFE_INTEGER, at, coerce=False), location,
            maximum=UNBOUNDED,
        )
    except InputError as error:
        if error.value is None:
            raise
        indexes, issues = error.value, list(error.issues)
    if len(set(indexes)) != len(indexes):
        issues.append(Issue(location, "value_error", "Field indexes must be unique."))
    if issues:
        raise InputError(issues, indexes)
    return indexes


def parse_template_instantiate(body: object) -> TemplateInstantiate:
    """Validate new inventory metadata, the template revision and optional field indexes.

    Raises:
        InputError: Invalid, unknown or repeated members.
    """
    data = object_value(body)
    issues = Issues()
    values = {
        **inventory_create_members(data, issues),
        "expected_revision": issues.check(lambda: member(data, "expected_revision", _revision)),
        "field_indexes": issues.check(lambda: member(data, "field_indexes", _field_indexes, optional=True)),
    }
    issues.reject_unknown(data, ("name", "description", "group_id", "expected_revision", "field_indexes"))
    issues.raise_any()
    return {key: value for key, value in values.items() if value is not UNDEFINED}


def list_templates(tx: Transaction) -> list[Template]:
    return tx.templates.list()


def require_template(tx: Transaction, template_id: str) -> Template:
    """Return the active template.

    Raises:
        DomainError: ``inventory_template_not_found``.
    """
    template = tx.templates.get(template_id)
    if template is None:
        raise DomainError("inventory_template_not_found", "Inventory template not found.")
    return template


def _snapshot(field: Field) -> TemplateField:
    return parse_template_field({
        "name": field.name,
        "field_type": field.field_type,
        "max_length": field.max_length,
        "is_required": field.is_required,
        "is_sortable": field.is_sortable,
        "reuse_deleted_ids": field.reuse_deleted_ids,
        "options": [{"name": option.name} for option in field.options],
    })


def create_template(tx: Transaction, data: TemplateCreate) -> Template:
    """Save explicit fields or capture an inventory's configuration without its data.

    Raises:
        DomainError: Missing source inventory or a changed configuration revision.
    """
    if "fields" in data:
        fields = data["fields"]
    else:
        source = require_inventory(tx, data["source_inventory_id"])
        if source.configuration_revision != data["expected_configuration_revision"]:
            raise DomainError(
                "inventory_configuration_conflict",
                "The inventory configuration has changed. Reload it before saving a template.",
            )
        fields = [_snapshot(field) for field in tx.fields.list(source.id)]
    stamp = timestamp()
    return tx.templates.create(Template(
        id=new_id(), name=data["name"], description=data["description"], revision=1, fields=tuple(fields),
        created_at=stamp, updated_at=stamp,
    ))


def _claim(tx: Transaction, template_id: str, expected: int) -> None:
    require_template(tx, template_id)
    if not tx.templates.claim(template_id, expected, MAX_SAFE_INTEGER, timestamp()):
        raise DomainError("inventory_template_conflict", "The template has changed. Reload it before continuing.")


def update_template(tx: Transaction, template_id: str, data: TemplateUpdate) -> Template:
    """Replace metadata and optionally the ordered fields; every accepted save consumes a revision.

    Raises:
        DomainError: Missing template or a stale revision (``inventory_template_conflict``).
    """
    _claim(tx, template_id, data["expected_revision"])
    changes = {key: data[key] for key in ("name", "description", "fields") if key in data}
    if not changes:
        return require_template(tx, template_id)
    return tx.templates.update(template_id, changes, timestamp())


def delete_template(tx: Transaction, template_id: str, expected_revision: int) -> None:
    """Clear the template's content and mark it deleted, keeping its identifier.

    Raises:
        DomainError: Missing template or a stale revision.
    """
    _claim(tx, template_id, expected_revision)
    stamp = timestamp()
    tx.templates.update(
        template_id, {"name": "", "description": None, "fields": (), "deleted_at": stamp}, stamp
    )


def instantiate_template(
    tx: Transaction, template_id: str, data: TemplateInstantiate
) -> tuple[Inventory, list[Field]]:
    """Create an empty inventory with new IDs from the selected fields of one template revision.

    Selected fields keep the template order at positions 0, 1, …; options keep
    their order and automatic ID counters start fresh.

    Returns:
        The new inventory and its fields with options.

    Raises:
        DomainError: Missing template or group, or a changed template revision.
        InputError: A field index outside the template revision.
    """
    template = require_template(tx, template_id)
    if template.revision != data["expected_revision"]:
        raise DomainError(
            "inventory_template_conflict", "The template has changed. Reload it before creating an inventory."
        )
    indexes = data.get("field_indexes")
    if indexes is not None and any(index >= len(template.fields) for index in indexes):
        raise InputError([Issue(
            ("field_indexes",), "value_error", "Selected fields must belong to the requested template revision."
        )])
    definitions = [
        definition for index, definition in enumerate(template.fields) if indexes is None or index in indexes
    ]
    inventory = create_inventory(tx, {key: data[key] for key in ("name", "description", "group_id") if key in data})
    for position, definition in enumerate(definitions):
        field = parse_template_field(definition)
        stamp = timestamp()
        field_id = new_id()
        tx.fields.create(Field(
            id=field_id, inventory_id=inventory.id, name=field["name"], field_type=field["field_type"],
            max_length=field["max_length"], is_required=field["is_required"], is_sortable=field["is_sortable"],
            reuse_deleted_ids=field["reuse_deleted_ids"], last_assigned_id=0, position=position,
            created_at=stamp, updated_at=stamp,
        ))
        for index, option in enumerate(field["options"]):
            tx.options.create(Option(new_id(), field_id, option["name"], index, stamp, stamp))
    return require_inventory(tx, inventory.id), tx.fields.list(inventory.id)
