"""Choices of select and multiselect fields."""

from typing import TypedDict

from .errors import DomainError
from .identity import new_id, timestamp
from .json_values import MAX_SAFE_INTEGER
from .ports import Transaction
from .records import Field, Option
from .validation import Issues, Location, member, name_value, object_value


class OptionInput(TypedDict):
    name: str


class OptionUpdate(TypedDict, total=False):
    name: str | None


def parse_option(body: object, location: Location = (), *, strict: bool = False) -> OptionInput:
    """Validate a new option; also used for the options of a new field.

    Args:
        strict: Reject unknown members, as the configuration editor does.

    Raises:
        InputError: The body is not an object with a valid name.
    """
    data = object_value(body, location)
    issues = Issues()
    value = {"name": issues.check(lambda: member(data, "name", name_value, location))}
    if strict:
        issues.reject_unknown(data, ("name",), location)
    issues.raise_any(value)
    return value


def parse_option_update(body: object, location: Location = (), *, strict: bool = False) -> OptionUpdate:
    """Validate an option rename; an absent or ``null`` name means unchanged.

    Args:
        strict: Reject unknown members, as the configuration editor does.
    """
    data = object_value(body, location)
    issues = Issues()
    name = issues.check(lambda: member(data, "name", name_value, location, nullable=True, optional=True))
    if strict:
        issues.reject_unknown(data, ("name",), location)
    value = {} if "name" not in data else {"name": name}
    issues.raise_any(value)
    return value


def _require_selectable(tx: Transaction, inventory_id: str, field_id: str) -> Field:
    # Imported here because field creation parses its initial options with this module.
    from .fields import require_field, supports_options

    field = require_field(tx, inventory_id, field_id)
    if not supports_options(field.field_type):
        raise DomainError("inventory_field_options_not_supported", "Inventory field type does not support options.")
    return field


def list_options(tx: Transaction, inventory_id: str, field_id: str) -> tuple[Option, ...]:
    """Return the active options of any active field in display order."""
    from .fields import require_field

    return require_field(tx, inventory_id, field_id).options


def create_option(tx: Transaction, inventory_id: str, field_id: str, data: OptionInput) -> Option:
    """Append an option after the last active position.

    Raises:
        DomainError: Missing field, a field without options, or exhausted positions.
    """
    _require_selectable(tx, inventory_id, field_id)
    position = tx.options.next_position(field_id)
    if position > MAX_SAFE_INTEGER:
        raise DomainError(
            "invalid_inventory_field_configuration", "The field option order has no remaining positions."
        )
    stamp = timestamp()
    return tx.options.create(Option(new_id(), field_id, data["name"], position, stamp, stamp))


def require_option(tx: Transaction, inventory_id: str, field_id: str, option_id: str) -> Option:
    """Return an active option of a select or multiselect field.

    Raises:
        DomainError: Missing field or option, or a field without options.
    """
    _require_selectable(tx, inventory_id, field_id)
    option = tx.options.get(field_id, option_id)
    if option is None:
        raise DomainError("inventory_field_option_not_found", "Inventory field option not found.")
    return option


def rename_option(tx: Transaction, inventory_id: str, field_id: str, option_id: str, data: OptionUpdate) -> Option:
    option = require_option(tx, inventory_id, field_id, option_id)
    name = data.get("name")
    if name is None or name == option.name:
        return option
    return tx.options.rename(field_id, option_id, name, timestamp())


def delete_option(tx: Transaction, inventory_id: str, field_id: str, option_id: str) -> None:
    """Delete an option; cells that selected it keep the stored reference.

    Raises:
        DomainError: Missing field or option, or a field without options.
    """
    require_option(tx, inventory_id, field_id, option_id)
    tx.options.tombstone(field_id, option_id, timestamp())
