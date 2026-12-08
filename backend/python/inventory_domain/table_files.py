"""Foreign CSV and Markdown tables: reading and explicit column mapping.

Port of ``exchange/table-reader.ts`` and ``table-validation.ts``. Reading
assigns no field types; a mapping turns source columns into new fields and
checks every source cell before anything is published.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypedDict

from .cells import CellInput, validate_values
from .errors import DomainError, ErrorCode, InputError, Issue
from .fields import parse_field_create
from .json_values import JSONValue
from .records import Field, Option
from .urls import is_web_address
from .validation import (
    JS_TRIM, JS_TRIM_EDGES, Issues, Location, array_value, case_fold, enum_value, integer_value, member,
    name_value, object_value, string_value,
)

MAX_TABLE_BYTES = 64 * 1024 * 1024
MAX_TABLE_COLUMNS = 1_000
MAX_TABLE_ROWS = 100_000
MAX_TABLE_CELLS = 1_000_000
TABLE_FIELD_TYPES = (
    "text", "number", "boolean", "checkbox", "date", "time", "datetime", "duration", "url", "select", "multiselect",
)
UNREADABLE = "The file cannot be read as a supported table."
LINE_BREAK = re.compile(r"\r\n|\r|\n")
SEPARATOR_CELL = re.compile(r":?-{3,}:?")
MARKDOWN_TOKEN = re.compile(
    rf"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{{|}}~])|<br[{JS_TRIM}]*/?>|&(?:amp|lt|gt|quot|apos|nbsp|#[0-9]+|#x[0-9a-f]+);",
    re.IGNORECASE,
)
ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": "\u00a0"}
NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?", re.IGNORECASE)
LINK = (
    re.compile(rf"\[([\s\S]+)\]\((https?://[^{JS_TRIM}]+)\)\Z", re.IGNORECASE),
    re.compile(rf"([\s\S]+) \((https?://[^{JS_TRIM}]+)\)\Z", re.IGNORECASE),
)

type TableFormat = Literal["csv", "markdown"]
type Delimiter = Literal[",", ";", "\t"]


@dataclass(frozen=True, slots=True)
class Table:
    """A rectangular table of raw cell strings; ``rows`` excludes the header."""

    headers: list[str]
    rows: list[list[str]]


class ColumnMapping(TypedDict, total=False):
    column: int
    name: str
    field_type: str
    separator: str


def _trim(text: str) -> str:
    return JS_TRIM_EDGES.sub("", text)


def unreadable(code: ErrorCode) -> DomainError:
    """Report a structural file problem, distinct from errors in mapped values."""
    return DomainError(code, UNREADABLE)


class _Rows:
    """Collect bounded rectangular records; the first one is the header."""

    def __init__(self) -> None:
        self.rows: list[list[str]] = []
        self.cells = 0

    def add(self, row: list[str]) -> None:
        self.cells += len(row)
        if len(row) > MAX_TABLE_COLUMNS or len(self.rows) > MAX_TABLE_ROWS or self.cells > MAX_TABLE_CELLS:
            raise unreadable("table_too_large")
        if self.rows and len(row) != len(self.rows[0]):
            raise unreadable("inconsistent_table_columns")
        self.rows.append(row)

    def finish(self) -> Table:
        if not self.rows or all(not _trim(header) for header in self.rows[0]):
            raise unreadable("empty_table")
        return Table(self.rows[0], self.rows[1:])


def _read_csv(source: str, delimiter: str) -> Table:
    """Read CSV records, keeping quoted line breaks, empty cells and literal whitespace.

    Blank physical lines are skipped; a quoted empty record is kept.
    """
    table = _Rows()
    special = re.compile(f'[\r\n"{re.escape(delimiter)}]')
    row: list[str] = []
    cell = ""
    state = "start"
    index, length = 0, len(source)

    def end_cell() -> None:
        nonlocal cell, state
        row.append(cell)
        if len(row) > MAX_TABLE_COLUMNS:
            raise unreadable("table_too_large")
        cell, state = "", "start"

    while index < length:
        character = source[index]
        if character == delimiter:
            end_cell()
            index += 1
        elif character in "\r\n":
            if row or cell or state != "start":
                end_cell()
                table.add(row)
            row = []
            index += 2 if source.startswith("\r\n", index) else 1
        elif character == '"' and state == "start":
            parts, index = [], index + 1
            while True:
                closing = source.find('"', index)
                if closing < 0:
                    raise unreadable("invalid_csv")
                parts.append(source[index:closing])
                if source.startswith('""', closing):
                    parts.append('"')
                    index = closing + 2
                else:
                    index = closing + 1
                    break
            cell += "".join(parts)
            state = "closed"
        elif character == '"' or state == "closed":
            raise unreadable("invalid_csv")
        else:
            match = special.search(source, index)
            end = match.start() if match else length
            cell += source[index:end]
            state = "unquoted"
            index = end
    if row or cell or state != "start":
        end_cell()
        table.add(row)
    return table.finish()


def _markdown_text(source: str) -> str:
    """Decode Markdown escapes, common entities and ``<br>`` once, without rendering."""

    def decode(match: re.Match[str]) -> str:
        if match[1] is not None:
            return match[1]
        token = match[0]
        if token.startswith("<"):
            return "\n"
        entity = token[1:-1]
        if not entity.startswith("#"):
            # JavaScript inserts "undefined" for case-folded names such as "&apoſ;".
            return ENTITIES.get(entity.lower(), "undefined")
        code = int(entity[2:], 16) if entity[1:2].lower() == "x" else int(entity[1:])
        return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "\ufffd"

    return MARKDOWN_TOKEN.sub(decode, source)


def _markdown_row(source: str) -> list[str]:
    """Split unescaped pipes of one line with optional outer pipes into trimmed raw cells."""
    cells: list[str] = []
    line = _trim(source)
    cell = ""
    pipes = 0
    index = 0
    while index < len(line):
        character = line[index]
        if character == "\\" and index + 1 < len(line):
            cell += character + line[index + 1]
            index += 1
        elif character == "|":
            cells.append(_trim(cell))
            cell = ""
            pipes += 1
            if len(cells) > MAX_TABLE_COLUMNS + 1:
                raise unreadable("table_too_large")
        else:
            cell += character
        index += 1
    if not pipes:
        raise unreadable("invalid_markdown_table")
    cells.append(_trim(cell))
    if line.startswith("|"):
        cells.pop(0)
    if cells and cells[-1] == "" and cell == "":
        cells.pop()
    return cells


def _read_markdown(source: str) -> Table:
    """Read one standalone pipe table; surrounding blank lines are allowed, other content is not."""
    table = _Rows()
    headers: list[str] | None = None
    separator = trailing_blank = False
    for line in LINE_BREAK.split(source):
        if not _trim(line):
            if headers is not None:
                trailing_blank = True
            continue
        if trailing_blank:
            raise unreadable("invalid_markdown_table")
        row = _markdown_row(line)
        if headers is None:
            headers = row
            table.add([_markdown_text(cell) for cell in row])
        elif not separator:
            if len(row) != len(headers) or not all(SEPARATOR_CELL.fullmatch(cell) for cell in row):
                raise unreadable("invalid_markdown_table")
            separator = True
        else:
            table.add([_markdown_text(cell) for cell in row])
    if headers is None or not separator:
        raise unreadable("invalid_markdown_table")
    return table.finish()


def parse_table(content: bytes, table_format: TableFormat, delimiter: Delimiter = ",") -> Table:
    """Decode a bounded UTF-8 table file (an optional BOM is ignored) into raw cell strings.

    Raises:
        DomainError: ``table_too_large``, ``invalid_table_encoding``, ``empty_table``,
            ``invalid_csv``, ``invalid_markdown_table`` or ``inconsistent_table_columns``.
    """
    if len(content) > MAX_TABLE_BYTES:
        raise unreadable("table_too_large")
    try:
        source = content.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as error:
        raise unreadable("invalid_table_encoding") from error
    if table_format == "markdown":
        return _read_markdown(source)
    return _read_csv(source, delimiter)


def _separator(value: object, location: Location) -> str:
    text = string_value(value, location, min_length=1)
    if len(text.encode("utf-16-le", "surrogatepass")) // 2 > 16:
        raise InputError([Issue(location, "too_big", "Too big: expected string to have <=16 characters")], text)
    return text


def _mapping(value: object, location: Location) -> ColumnMapping:
    data = object_value(value, location)
    issues = Issues()
    parsed = {
        "column": issues.check(lambda: member(
            data, "column", lambda entry, at: integer_value(entry, 0, MAX_TABLE_COLUMNS - 1, at, coerce=False),
            location,
        )),
        "name": issues.check(lambda: member(data, "name", name_value, location)),
        "field_type": issues.check(lambda: member(
            data, "field_type", lambda entry, at: enum_value(entry, TABLE_FIELD_TYPES, at), location,
        )),
        "separator": issues.check(lambda: member(data, "separator", _separator, location, optional=True)),
    }
    issues.reject_unknown(data, parsed, location)
    parsed = {key: entry for key, entry in parsed.items() if key != "separator" or isinstance(entry, str)}
    issues.raise_any(parsed)
    return parsed  # type: ignore[return-value]


def parse_column_mappings(
    value: object, location: Location = (), *, column_count: int | None = None,
) -> list[ColumnMapping]:
    """Validate mapped columns like ``tableColumnMappingsSchema``.

    Args:
        column_count: When given, every mapped column must exist in the source table.

    Raises:
        InputError: Invalid mappings, a repeated source column, a separator on a
            non-multiselect column or a missing source column.
    """
    issues = Issues()
    mappings = issues.check(
        lambda: array_value(value, _mapping, location, maximum=MAX_TABLE_COLUMNS, minimum=1)
    )
    if mappings is not None and not issues.aborted:
        columns: set[object] = set()
        for index, mapping in enumerate(mappings):
            if mapping is None:
                continue
            if mapping.get("column") in columns:
                issues.items.append(Issue(
                    (*location, index, "column"), "value_error", "A source column can only be mapped once."
                ))
            columns.add(mapping.get("column"))
            if "separator" in mapping and mapping.get("field_type") != "multiselect":
                issues.items.append(Issue(
                    (*location, index, "separator"), "value_error",
                    "Only multiple-choice columns use a cell separator.",
                ))
        if column_count is not None:
            for index, mapping in enumerate(mappings):
                column = None if mapping is None else mapping.get("column")
                if isinstance(column, int) and column >= column_count:
                    issues.items.append(Issue(
                        (*location, index, "column"), "value_error", "The mapped source column does not exist.",
                    ))
    issues.raise_any(mappings)
    return mappings


class _InvalidCell(Exception):
    def __init__(self, code: str = "invalid_value"):
        super().__init__(code)
        self.code = code


def _scalar_value(text: str, field_type: str) -> JSONValue | None:
    """Convert one cell after an explicit type choice; ``None`` marks an empty optional cell."""
    if text == "":
        return None
    if field_type == "text":
        return text
    source = _trim(text)
    if not source:
        return None
    if field_type in {"number", "duration"}:
        if not NUMBER_TEXT.fullmatch(source):
            raise _InvalidCell
        return float(source)
    if field_type in {"boolean", "checkbox"}:
        if source not in {"true", "false"}:
            raise _InvalidCell
        return source == "true"
    if field_type == "url":
        if is_web_address(source):
            return {"url": source}
        for pattern in LINK:
            if link := pattern.match(text):
                return {"label": link[1], "url": link[2]}
        raise _InvalidCell
    return source


class _Choices:
    """The options of one select column, named in order of first appearance."""

    def __init__(self, field: dict, separator: str):
        self.field = field
        self.separator = separator
        self.names: dict[str, str] = {}
        self.folded: dict[str, str] = {}

    def value(self, text: str) -> JSONValue | None:
        if not _trim(text):
            return None
        multiple = self.field["field_type"] == "multiselect"
        pending: dict[str, str] = {}
        selected: dict[str, None] = {}
        for candidate in text.split(self.separator) if multiple else [text]:
            if not _trim(candidate):
                continue
            try:
                name = name_value(candidate)
            except InputError as error:
                raise _InvalidCell("invalid_option_name") from error
            key = case_fold(name)
            existing = self.folded.get(key, pending.get(key))
            if existing is not None and existing != name:
                raise _InvalidCell("conflicting_option_name")
            if existing is None:
                pending[key] = name
            selected[name] = None
        if len(self.names) + len(pending) > 100:
            raise _InvalidCell("too_many_options")
        # Inferred names are kept only after the whole cell passed.
        for key, name in pending.items():
            option = f"o{self.field['key']}_{len(self.names) + 1}"
            self.names[name] = option
            self.folded[key] = name
            self.field["options"].append({"key": option, "available": True, "name": name})
        keys = [self.names[name] for name in selected]
        if multiple:
            return keys or None
        return keys[0]


@dataclass(frozen=True, slots=True)
class MappingResult:
    """Cell issues, or the portable fields and items of a valid mapping."""

    issues: list[dict]
    fields: list[dict]
    items: list[dict]

    @property
    def valid(self) -> bool:
        return not self.issues


def _check_cell(field: dict, value: JSONValue) -> None:
    stamp = ""
    validate_values([CellInput(field["key"], value)], [Field(
        id=field["key"], inventory_id="", name=field["name"], field_type=field["field_type"],
        max_length=field["max_length"], is_required=False, is_sortable=True, reuse_deleted_ids=False,
        last_assigned_id=0, position=0, created_at=stamp, updated_at=stamp,
        options=tuple(
            Option(id=option["key"], field_id=field["key"], name="", position=0, created_at=stamp, updated_at=stamp)
            for option in field["options"]
        ),
    )])


def validate_table_mapping(table: Table, columns: object) -> MappingResult:
    """Check every source cell against explicitly mapped new fields.

    Issue coordinates are zero-based source data rows and columns.

    Raises:
        InputError: Invalid mappings or a column the table does not have.
    """
    mappings = sorted(
        parse_column_mappings(columns, column_count=len(table.headers)), key=lambda mapping: mapping["column"]
    )
    issues: list[dict] = []
    fields: list[dict] = []
    items: list[dict] = [{"key": f"i{index}", "values": []} for index in range(1, len(table.rows) + 1)]
    for mapping in mappings:
        column, field_type = mapping["column"], mapping["field_type"]
        field = {
            "key": f"f{column + 1}", "name": mapping["name"], "field_type": field_type,
            "max_length": 1000 if field_type == "text" else None, "is_required": False, "is_sortable": True,
            "reuse_deleted_ids": False, "last_assigned_id": 0, "options": [],
        }
        selection = field_type in {"select", "multiselect"}
        convert: Callable[[str], JSONValue | None] = (
            _Choices(field, mapping.get("separator", ";")).value if selection
            else lambda text: _scalar_value(text, field_type)
        )
        for row, cells in enumerate(table.rows):
            try:
                value = convert(cells[column])
                if value is None:
                    continue
                _check_cell(field, value)
                items[row]["values"].append({"field": field["key"], "value": value})
            except _InvalidCell as error:
                issues.append({"row": row, "column": column, "code": error.code})
            except DomainError as error:
                if error.code != "invalid_inventory_item_value":
                    raise
                issues.append({"row": row, "column": column, "code": "invalid_value"})
        if selection and not field["options"]:
            issues.append({"column": column, "code": "missing_options"})
        else:
            parse_field_create({
                "name": field["name"], "field_type": field_type,
                **({} if field["max_length"] is None else {"max_length": field["max_length"]}),
                "options": [{"name": option["name"]} for option in field["options"]],
            })
        fields.append(field)
    issues.sort(key=lambda issue: (issue.get("row", -1), issue["column"]))
    return MappingResult(issues, fields, items)
