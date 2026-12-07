"""Stable domain failures and request validation issues."""

from dataclasses import dataclass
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
    """

    loc: tuple[str | int, ...]
    type: str
    msg: str


class InputError(Exception):
    """Reject new user input before any persistence change."""

    def __init__(self, issues: list[Issue]):
        super().__init__("; ".join(issue.msg for issue in issues))
        self.issues = tuple(issues)
