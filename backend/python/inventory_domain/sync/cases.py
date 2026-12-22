"""Open cases and their resolution (``contracts/sync/spec.md`` section 10).

A case found by :func:`inventory_domain.sync.merge.merge` is opened with an ID
and version 1. A resolution names the case version it was decided on; the
server checks it, re-checks automatic numbers against the current state and
returns the documents to publish. Pure functions: the caller stores cases and
documents in one transaction.
"""

from collections.abc import Mapping
from typing import Any

from ..errors import DomainError
from ..items import next_number
from .canonical import canonical_text, values_equal
from .merge import KIND_ORDER, MISSING, PARENTS, Document, _cells, _live


CHOICES: dict[str, tuple[str, ...]] = {
    "integrity": ("confirmed",),
    "creation": ("confirmed", "proposed"),
    "deletion": ("confirmed", "proposed"),
    "content": ("confirmed", "proposed", "both"),
    "number": ("confirmed", "proposed"),
}

type Numbers = dict[str, dict[str, int]]


def _attachment_hashes(value: object, found: set[str]) -> None:
    if isinstance(value, dict):
        if value.get("kind") == "attachment" and isinstance(value.get("sha256"), str):
            found.add(value["sha256"])
        for entry in value.values():
            _attachment_hashes(entry, found)
    elif isinstance(value, list):
        for entry in value:
            _attachment_hashes(entry, found)


def open_case(found: Mapping[str, Any], case_id: str) -> dict[str, Any]:
    """Open a merge case: add its ID, version 1, status and the originals it keeps referenced.

    ``files`` lists the SHA-256 of every attachment document the case holds
    (withheld, deleted or confirmed alternatives); those originals must stay
    stored while the case is open.
    """
    hashes: set[str] = set()
    _attachment_hashes(dict(found), hashes)
    return {"id": case_id, "version": 1, "status": "open", **found, "files": sorted(hashes)}


def choices(case: Mapping[str, Any]) -> tuple[str, ...]:
    """The choices a resolution of this case may name ("both" only for rows)."""
    allowed = CHOICES[case["kind"]]
    if case["kind"] == "content" and case["object"]["kind"] != "item":
        allowed = tuple(choice for choice in allowed if choice != "both")
    return allowed


class _State:
    """The confirmed documents with the changes of one resolution on top."""

    def __init__(self, documents: Mapping[str, Document]) -> None:
        self.documents = documents
        self.changed: dict[str, Document] = {}

    def get(self, object_id: str) -> Document | None:
        return self.changed.get(object_id, self.documents.get(object_id))

    def put(self, doc: Document) -> None:
        self.changed[doc["id"]] = doc

    def ids(self) -> list[str]:
        return sorted(set(self.documents) | set(self.changed))

    def live(self, kind: str) -> list[Document]:
        docs = (self.get(i) for i in self.ids())
        return [doc for doc in docs if _live(doc) and doc.get("kind") == kind]

    def set(self, object_id: str, path: list[str], value: object) -> None:
        """Set or (for ``MISSING``) remove a member or cell of a live document."""
        doc = self.get(object_id)
        if not path:
            if value is not MISSING:
                self.put(value)  # type: ignore[arg-type]
            return
        if not _live(doc):
            raise _Rejected("invalid-resolution", f"{object_id} is not live.")
        doc = dict(doc)
        if path[0] == "cells":
            cells = dict(_cells(doc))
            if value is MISSING:
                cells.pop(path[1], None)
            else:
                cells[path[1]] = value
            doc["cells"] = cells
        elif value is MISSING:
            doc.pop(path[0], None)
        else:
            doc[path[0]] = value
        self.put(doc)

    def tombstone(self, object_id: str) -> None:
        doc = self.get(object_id)
        if _live(doc):
            self.put({"kind": doc["kind"], "id": object_id, "deleted": True})

    def result(self) -> list[Document]:
        order = {kind: index for index, kind in enumerate(KIND_ORDER)}
        return sorted(
            (doc for i, doc in self.changed.items() if canonical_text(doc) != canonical_text(self.documents.get(i))),
            key=lambda doc: (order.get(doc["kind"], len(order)), doc["id"]),
        )


class _Rejected(Exception):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code, self.details = code, details


def _numbers_of(state: _State, field_id: str, without: str | None = None) -> list[int]:
    numbers = []
    for item in state.live("item"):
        value = _cells(item).get(field_id)
        if item["id"] != without and isinstance(value, int) and not isinstance(value, bool):
            numbers.append(value)
    return sorted(numbers)


def _assign(state: _State, item_id: str, field_id: str, numbers: Numbers) -> None:
    """Give a row the next automatic number of a field by its rule and advance the high-water mark."""
    field = state.get(field_id)
    if not _live(field):
        raise _Rejected("invalid-resolution", f"Field {field_id} is not live.")
    reused = _numbers_of(state, field_id, without=item_id) if field.get("reuse_deleted_ids") else None
    try:
        number = next_number(reused, field["last_assigned_id"])
    except DomainError as error:
        raise _Rejected("number-exhausted", str(error)) from error
    state.set(item_id, ["cells", field_id], number)
    if number > field["last_assigned_id"]:
        state.put(field | {"last_assigned_id": number})
    numbers.setdefault(item_id, {})[field_id] = number


def _holders(state: _State, field_id: str, number: object, without: str) -> list[str]:
    return [
        item["id"] for item in state.live("item")
        if item["id"] != without and field_id in _cells(item) and values_equal(_cells(item)[field_id], number)
    ]


def _withheld(case: Mapping[str, Any], state: _State) -> None:
    for unit in case["withheld"]:
        state.set(unit["object"]["id"], unit["path"], unit.get("proposed", MISSING))


def _release_unbound(state: _State, item_id: str) -> None:
    """Delete the row's attachments that its attachment cells no longer reference, as 1.1.0 does on save."""
    item = state.get(item_id)
    if not _live(item):
        return
    for attachment in state.live("attachment"):
        if attachment.get("item_id") != item_id:
            continue
        if attachment["id"] not in (_cells(item).get(attachment.get("field_id")) or []):
            state.tombstone(attachment["id"])


def _cascade(state: _State, root_id: str) -> None:
    """Delete a root with the effects of spec section 5.9 on the current state."""
    root = state.get(root_id)
    if not _live(root):
        return
    deleted = {root_id}
    state.tombstone(root_id)
    for kind in KIND_ORDER:
        for doc in state.live(kind):
            if kind == "inventory" and doc.get("group_id") in deleted:
                state.set(doc["id"], ["group_id"], None)
            elif any(doc.get(key) in deleted for key in PARENTS.get(kind, ())):
                deleted.add(doc["id"])
                state.tombstone(doc["id"])
    for item in state.live("item"):
        for field_id in sorted(set(_cells(item)) & deleted):
            state.set(item["id"], ["cells", field_id], MISSING)


def _apply_number(case: Mapping[str, Any], choice: str, state: _State) -> Numbers:
    item_id = case["object"]["id"]
    proposed_numbers = {entry["field_id"]: entry["number"] for entry in case["collisions"]}
    _withheld(case, state)
    numbers: Numbers = {}
    for field_id in sorted(proposed_numbers):
        holders = _holders(state, field_id, proposed_numbers[field_id], without=item_id)
        if not holders:
            continue  # The number became free meanwhile; the proposed row keeps it.
        if choice == "confirmed":
            _assign(state, item_id, field_id, numbers)
        else:
            for holder in holders:
                _assign(state, holder, field_id, numbers)
    return numbers


def _copy(case: Mapping[str, Any], original: Document, state: _State) -> tuple[dict, dict, dict]:
    """The confirmed row with the proposed values of all conflicting members, its cells and the
    inventory's live fields by ID."""
    copy = dict(original)
    cells = dict(_cells(original))
    for member in case["members"]:
        path, value = member["path"], member.get("proposed", MISSING)
        if path[0] == "cells":
            if value is MISSING:
                cells.pop(path[1], None)
            else:
                cells[path[1]] = value
        elif value is MISSING:
            copy.pop(path[0], None)
        else:
            copy[path[0]] = value
    fields = {field["id"]: field for field in state.live("field") if field.get("inventory_id") == original["inventory_id"]}
    return copy, cells, fields


def _attachment_cells(cells: Mapping[str, Any], fields: Mapping[str, Document]) -> list[str]:
    return [
        field_id for field_id, value in cells.items()
        if fields.get(field_id, {}).get("field_type") == "attachment" and isinstance(value, list)
    ]


def copied_ids(case: Mapping[str, Any], documents: Mapping[str, Document]) -> list[str]:
    """The IDs a "both" resolution names in ``new_ids`` (spec 10.3): the row, then every attachment
    the copy's attachment cells reference; empty when the row is not live."""
    state = _State(documents)
    original = state.get(case["object"]["id"])
    if not _live(original):
        return []
    _copy_doc, cells, fields = _copy(case, original, state)
    found = [original["id"]]
    for field_id in _attachment_cells(cells, fields):
        found += [value for value in cells[field_id] if isinstance(value, str) and value not in found]
    return found


def _apply_both(case: Mapping[str, Any], resolution: Mapping[str, Any], state: _State) -> Numbers:
    """Keep the confirmed row and add a copy with the proposed values (spec 10.3)."""
    item_id = case["object"]["id"]
    original = state.get(item_id)
    if not _live(original):
        raise _Rejected("invalid-resolution", f"Row {item_id} is not live.")
    copy, cells, fields = _copy(case, original, state)
    new_ids = resolution.get("new_ids")
    order_key = resolution.get("order_key")
    if not isinstance(new_ids, dict) or not isinstance(order_key, str) or item_id not in new_ids:
        raise _Rejected("invalid-resolution", "A copy needs new IDs and an order key.")
    candidates = {unit["object"]["id"]: unit.get("proposed") for unit in case["withheld"]}
    for field_id in _attachment_cells(cells, fields):
        value = cells[field_id]
        mapped = []
        for attachment_id in value:
            source = candidates.get(attachment_id) or state.get(attachment_id)
            if not _live(source) or attachment_id not in new_ids:
                raise _Rejected("invalid-resolution", f"Attachment {attachment_id} cannot be copied.")
            state.put(source | {"id": new_ids[attachment_id], "item_id": new_ids[item_id]})
            mapped.append(new_ids[attachment_id])
        cells[field_id] = mapped
    copy_id = new_ids[item_id]
    if state.get(copy_id) is not None:
        raise _Rejected("invalid-resolution", f"ID {copy_id} is already used.")
    state.put(copy | {"id": copy_id, "order_key": order_key, "cells": cells})
    numbers: Numbers = {}
    for field_id in sorted(fields):
        if fields[field_id].get("field_type") == "id":
            _assign(state, copy_id, field_id, numbers)
    return numbers


def resolve(case: Mapping[str, Any], resolution: Mapping[str, Any],
            documents: Mapping[str, Document]) -> dict[str, Any]:
    """Decide a resolution against the current confirmed state.

    Args:
        case: The stored case (``status`` ``open`` or ``resolved``).
        resolution: ``case_id``, ``case_version``, ``choice`` and, where
            numbers are assigned, the ``numbers`` the device showed; a copy
            ("both") also names ``new_ids`` (row and copied attachments) and
            its ``order_key``.
        documents: The current confirmed documents by ID.

    Returns:
        ``applied`` with the changed ``documents`` and the resolved ``case``;
        ``confirmed`` for a late decision equal to the one taken;
        ``superseded`` for a late different decision (the device keeps its
        alternative as a new proposal); or ``rejected`` with an ``error`` code
        (``number-changed`` also carries the new ``numbers`` proposal).
    """
    choice = resolution.get("choice")
    if resolution.get("case_id") != case["id"]:
        return {"status": "rejected", "error": "invalid-resolution"}
    if case["status"] == "resolved":
        decided = case["resolution"]
        if resolution.get("case_version") == decided["case_version"]:
            status = "confirmed" if choice == decided["choice"] else "superseded"
            return {"status": status, "resolution": decided}
        return {"status": "rejected", "error": "stale-case", "case_version": case["version"]}
    if resolution.get("case_version") != case["version"]:
        return {"status": "rejected", "error": "stale-case", "case_version": case["version"]}
    if choice not in choices(case):
        return {"status": "rejected", "error": "invalid-choice"}

    state = _State(documents)
    numbers: Numbers = {}
    try:
        if choice == "proposed" and case["kind"] == "deletion" and case["deleted_by"] == "confirmed":
            for unit in case["deleted"]:
                state.set(unit["object"]["id"], unit["path"], unit["base"])
            _withheld(case, state)
        elif choice == "proposed" and case["kind"] == "deletion":
            _cascade(state, case["root"]["id"])
        elif case["kind"] == "number":
            numbers = _apply_number(case, choice, state)
        elif choice == "both":
            numbers = _apply_both(case, resolution, state)
        elif choice == "proposed" and case["kind"] == "content":
            for member in case["members"]:
                state.set(case["object"]["id"], member["path"], member.get("proposed", MISSING))
            _withheld(case, state)
            _release_unbound(state, case["object"]["id"])
        elif choice == "proposed":
            _withheld(case, state)
    except _Rejected as rejected:
        return {"status": "rejected", "error": rejected.code, **rejected.details}
    if canonical_text(numbers) != canonical_text(resolution.get("numbers", {})):
        return {"status": "rejected", "error": "number-changed", "numbers": numbers}
    decided = {"choice": choice, "case_version": case["version"]}
    if numbers:
        decided["numbers"] = numbers
    if choice == "both":
        decided |= {"new_ids": resolution["new_ids"], "order_key": resolution["order_key"]}
    resolved = {**case, "version": case["version"] + 1, "status": "resolved", "resolution": decided}
    return {"status": "applied", "documents": state.result(), "case": resolved}
