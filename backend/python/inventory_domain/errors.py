"""Stable domain failures and request validation issues."""

from dataclasses import dataclass, field
from typing import Literal


ErrorCode = Literal[
    "inventory_not_found",
    "inventory_group_not_found",
    "inventory_template_not_found",
    "inventory_template_conflict",
    "inventory_field_not_found",
    "inventory_field_option_not_found",
    "inventory_field_options_not_supported",
    "inventory_item_not_found",
    "inventory_item_conflict",
    "inventory_configuration_conflict",
    "inventory_view_conflict",
    "inventory_attachment_not_found",
    "attachment_already_attached",
    "automatic_id_exhausted",
    "invalid_inventory_field_configuration",
    "invalid_inventory_item_value",
    "invalid_inventory_archive",
    "unsupported_inventory_archive_version",
    "inventory_export_not_found",
    "inventory_export_conflict",
    "inventory_export_unavailable",
    "inventory_import_not_found",
    "inventory_import_conflict",
    "invalid_inventory_table_values",
    "table_too_large",
    "invalid_table_encoding",
    "empty_table",
    "invalid_csv",
    "invalid_markdown_table",
    "inconsistent_table_columns",
    "invalid_backup_archive",
    "backup_not_found",
    "backup_conflict",
    "backup_restore_not_found",
    "application_data_changed",
    "application_settings_unavailable",
]


class DomainError(Exception):
    """Report a business rule violation with the code established by the 1.1.0 API.

    Transport adapters map the code to a status; the domain stays transport-neutral.
    """

    def __init__(self, code: ErrorCode, message: str, item_id: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.item_id = item_id


@dataclass(frozen=True, slots=True)
class Issue:
    """One input problem in the shape of a legacy Zod issue.

    Attributes:
        loc: Path inside the request body, without the leading ``"body"``.
        type: Zod issue code, with ``custom`` reported as ``value_error``.
        msg: Human-readable explanation.
        aborts: Whether Zod stops refinements of enclosing schemas after this
            issue (type, enum and union mismatches, oversized arrays). Range,
            length, key and rule issues let enclosing refinements still run.
    """

    loc: tuple[str | int, ...]
    type: str
    msg: str
    aborts: bool = field(default=False, compare=False)


class InputError(Exception):
    """Reject new user input before any persistence change.

    Attributes:
        issues: The problems found, in Zod's reporting order.
        value: The parsed value despite the issues, which enclosing rules
            inspect like Zod refinements; ``None`` if parsing aborted.
    """

    def __init__(self, issues: list[Issue], value: object = None):
        super().__init__("; ".join(issue.msg for issue in issues))
        self.issues = tuple(issues)
        self.value = value
