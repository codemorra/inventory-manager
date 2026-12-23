"""Open cases and their resolution (``contracts/sync/spec.md`` section 10).

A case found by :func:`inventory_domain.sync.merge.merge` is opened with an ID
and version 1. A resolution names the case version it was decided on; the
server checks it, re-checks automatic numbers against the current state and
returns the documents to publish. Pure functions: the caller stores cases and
documents in one transaction.

The state may have moved on since the case was opened, so a decision applies what is left of it: parts
whose field, group, row or attachment is gone are left out, and a choice whose object is gone or of
which nothing is left is refused (spec section 10.2). What a decision publishes names live objects only.
"""

from collections.abc import Callable, Mapping
from typing import Any

from ..errors import DomainError
from ..items import next_number
from .canonical import canonical_text, values_equal
from .merge import KIND_ORDER, MISSING, PARENTS, Document, _cells, _deleted, _live, _same
from .protocol import unresolved_references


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
        # Whether a part of the decision was left out because what it needs is gone.
        self.left_out = False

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
        """Set or (for ``MISSING``) remove a member or cell of a live document; left out if it is gone."""
        doc = self.get(object_id)
        if not path:
            if value is not MISSING:
                self.put(value)  # type: ignore[arg-type]
            return
        if not _live(doc):
            self.left_out = True
            return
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

    def settle(self) -> None:
        """Leave out what the changes name but is gone: objects without a live parent, attachments their
        cell does not name, cells of deleted fields, deleted attachments and groups."""
        pending = set(self.changed)
        for i, doc in self.changed.items():
            before = self.documents.get(i)
            if _deleted(doc) and _live(before) and before["kind"] == "attachment":
                pending.add(before["item_id"])
        while pending:
            again: set[str] = set()
            for i in sorted(pending):
                doc = self.get(i)
                if not _live(doc):
                    continue
                if i in self.changed and not self._placed(doc):
                    del self.changed[i]
                    self.left_out = True
                    again |= set(self.changed)
                    continue
                kept = self._without_gone(doc)
                if canonical_text(kept) != canonical_text(doc):
                    self.put(kept)
                    self.left_out = True
                    again |= set(self.changed)
            pending = again

    def _placed(self, doc: Document) -> bool:
        """Whether the parents of a document are live and, for an attachment, its cell names it."""
        if not all(_live(self.get(doc[key])) for key in PARENTS.get(doc["kind"], ())):
            return False
        if doc["kind"] != "attachment":
            return True
        return doc["id"] in (_cells(self.get(doc["item_id"])).get(doc["field_id"]) or [])

    def _without_gone(self, doc: Document) -> Document:
        """The document without its cells and attachment entries that are not live, and with its confirmed
        group instead of one that is not."""
        if doc["kind"] == "inventory" and doc.get("group_id") is not None and not _live(self.get(doc["group_id"])):
            current = (self.documents.get(doc["id"]) or {}).get("group_id")
            return {**doc, "group_id": current if current is not None and _live(self.get(current)) else None}
        if doc["kind"] == "item":
            return {**doc, "cells": _live_cells(_cells(doc), self.get, lambda i: _live(self.get(i)))}
        return doc

    def result(self) -> list[Document]:
        order = {kind: index for index, kind in enumerate(KIND_ORDER)}
        return sorted(
            (doc for i, doc in self.changed.items() if canonical_text(doc) != canonical_text(self.documents.get(i))),
            key=lambda doc: (order.get(doc["kind"], len(order)), doc["id"]),
        )


def _live_cells(
    cells: Mapping[str, Any], field_of: Callable[[str], Document | None], attached: Callable[[str], bool],
) -> dict[str, Any]:
    """The cells of live fields; an attachment cell keeps only entries that are ``attached`` and goes
    with its last one, as a cleared cell does."""
    kept = {}
    for field_id, value in cells.items():
        field = field_of(field_id)
        if not _live(field):
            continue
        if field.get("field_type") == "attachment" and isinstance(value, list):
            value = [entry for entry in value if attached(entry)]
            if not value:
                continue
        kept[field_id] = value
    return kept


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


def _restore(case: Mapping[str, Any], state: _State) -> None:
    """Restore what a confirmed deletion removed and is still missing; what is live again stays as it is."""
    for unit in case["deleted"]:
        object_id, path = unit["object"]["id"], unit["path"]
        now = state.get(object_id)
        if not path:
            if not _live(now):
                state.put(unit["base"])
            continue
        current = _cells(now).get(path[1], MISSING) if path[0] == "cells" else (now or {}).get(path[0])
        if current is MISSING or current is None:
            state.set(object_id, path, unit["base"])


def _raise_marks(state: _State) -> None:
    """Keep the high-water marks of the automatic numbers the changes touch at or above their confirmed
    value and every number a changed row holds, so no later number is a duplicate."""
    marks: dict[str, int] = {}
    for doc in list(state.changed.values()):
        if not _live(doc):
            continue
        if doc["kind"] == "field":
            before = state.documents.get(doc["id"])
            marks[doc["id"]] = max(marks.get(doc["id"], 0), before["last_assigned_id"] if _live(before) else 0)
        for field_id, value in _cells(doc).items():
            if isinstance(value, int) and not isinstance(value, bool):
                marks[field_id] = max(marks.get(field_id, 0), value)
    for field_id, mark in marks.items():
        field = state.get(field_id)
        if _live(field) and field.get("field_type") == "id" and field["last_assigned_id"] < mark:
            state.put(field | {"last_assigned_id": mark})


def _renumber_taken(case: Mapping[str, Any], state: _State, numbers: Numbers) -> None:
    """Give a row the decision adds, brings back or changes the next number where another row holds its
    number. Rows restored together keep equal numbers they had before (historical duplicates)."""
    bases: dict[tuple[str, str], object] = {}
    for unit in case.get("deleted", []):
        object_id, path = unit["object"]["id"], unit["path"]
        if path[:1] == ["cells"]:
            bases[object_id, path[1]] = unit["base"]
        elif not path:
            bases |= {(object_id, field_id): value for field_id, value in _cells(unit["base"]).items()}
    changed = [doc for _, doc in sorted(state.changed.items()) if _live(doc) and doc["kind"] == "item"]
    touched = {
        field_id for item in changed for field_id in _cells(item) if (state.get(field_id) or {}).get("field_type") == "id"
    }
    if not touched:
        return
    holders: dict[tuple[str, str], set[str]] = {}
    for item in state.live("item"):
        for field_id in touched & set(_cells(item)):
            holders.setdefault((field_id, canonical_text(_cells(item)[field_id])), set()).add(item["id"])
    for item in changed:
        before = _cells(state.documents.get(item["id"]))
        for field_id in sorted(touched & set(_cells(item))):
            number = _cells(item)[field_id]
            if _same(before.get(field_id, MISSING), number):
                continue
            restored = _same(bases.get((item["id"], field_id), MISSING), number)
            others = holders[field_id, canonical_text(number)] - {item["id"]}
            if any(not restored or field_id in _cells(state.documents.get(other)) for other in others):
                holders[field_id, canonical_text(number)] = others
                _assign(state, item["id"], field_id, numbers)


def _withheld(case: Mapping[str, Any], state: _State) -> None:
    """Apply the withheld changes. Of a whole document whose base the case holds only the members the
    device changed are applied, so an object that is live again keeps its later changes."""
    bases = {unit["object"]["id"]: unit["base"] for unit in case.get("deleted", []) if not unit["path"]}
    for unit in case["withheld"]:
        object_id, proposed = unit["object"]["id"], unit.get("proposed", MISSING)
        base = bases.get(object_id)
        if unit["path"] or not (_live(base) and _live(state.get(object_id)) and proposed is not MISSING and _live(proposed)):
            state.set(object_id, unit["path"], proposed)
            continue
        for key in sorted((set(base) | set(proposed)) - {"cells"}):
            if not _same(base.get(key, MISSING), proposed.get(key, MISSING)):
                state.set(object_id, [key], proposed.get(key, MISSING))
        for field_id in sorted(set(_cells(base)) | set(_cells(proposed))):
            value = _cells(proposed).get(field_id, MISSING)
            if not _same(_cells(base).get(field_id, MISSING), value):
                state.set(object_id, ["cells", field_id], value)


def _release_unbound(state: _State) -> None:
    """Delete the attachments the cells of a changed row no longer name, as 1.1.0 does on save."""
    for attachment in state.live("attachment"):
        item = state.changed.get(attachment["item_id"])
        if _live(item) and attachment["id"] not in (_cells(item).get(attachment["field_id"]) or []):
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
    state.settle()
    numbers: Numbers = {}
    if not _live(state.get(item_id)):
        return numbers  # The row cannot exist any more; keeping the confirmed state only closes the case.
    for field_id in sorted(proposed_numbers):
        if not _live(state.get(field_id)):
            continue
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
    inventory's live fields by ID. Values of deleted fields and deleted attachments are left out."""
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
    kept = _live_cells(cells, fields.get, lambda i: _live(_attachment(case, state, i)))
    state.left_out = state.left_out or kept != cells
    return copy, kept, fields


def _attachment(case: Mapping[str, Any], state: _State, attachment_id: str) -> Document | None:
    """The attachment a copy takes over: the withheld alternative, else the confirmed one."""
    for unit in case["withheld"]:
        if unit["object"]["id"] == attachment_id and _live(unit.get("proposed")):
            return unit["proposed"]
    return state.get(attachment_id)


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
    if state.left_out and canonical_text(copy | {"cells": cells}) == canonical_text(original):
        raise _Rejected("invalid-resolution", "Nothing of the alternative is left.")
    for field_id in _attachment_cells(cells, fields):
        value = cells[field_id]
        mapped = []
        for attachment_id in value:
            source = _attachment(case, state, attachment_id)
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


def _check_alternative(case: Mapping[str, Any], state: _State) -> None:
    """Refuse an alternative whose object or root is gone or of which nothing is left (spec section 10.2)."""
    target = (case.get("root") or case["object"])["id"]
    restores = case["kind"] == "deletion" and case["deleted_by"] == "confirmed"
    if (_deleted(state.documents.get(target)) and not restores) or not _live(state.get(target)):
        raise _Rejected("invalid-resolution", f"{target} does not exist any more.")
    if state.left_out and not state.result():
        raise _Rejected("invalid-resolution", "Nothing of the alternative is left.")


def _check_references(state: _State) -> None:
    """Refuse a decision that would publish a reference to an object that is not live: the server could
    not merge any later batch of the account."""
    if not state.changed:
        return
    before = unresolved_references(state.documents)
    broken = [entry for entry in unresolved_references({**state.documents, **state.changed}) if entry not in before]
    if broken:
        raise _Rejected("invalid-resolution", f"Unresolved references: {broken}")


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
            _restore(case, state)
            _withheld(case, state)
        elif choice == "proposed" and case["kind"] == "deletion":
            if not _live(documents.get(case["root"]["id"])):
                raise _Rejected("invalid-resolution", "The object is deleted already.")
            _cascade(state, case["root"]["id"])
        elif case["kind"] == "number":
            numbers = _apply_number(case, choice, state)
        elif choice == "both":
            numbers = _apply_both(case, resolution, state)
        elif choice == "proposed" and case["kind"] == "content":
            for member in case["members"]:
                state.set(case["object"]["id"], member["path"], member.get("proposed", MISSING))
            _withheld(case, state)
        elif choice == "proposed":
            _withheld(case, state)
        state.settle()
        _release_unbound(state)
        if choice == "proposed" and not (case["kind"] == "deletion" and case["deleted_by"] == "proposed"):
            _check_alternative(case, state)
        _raise_marks(state)
        _renumber_taken(case, state, numbers)
        _check_references(state)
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
