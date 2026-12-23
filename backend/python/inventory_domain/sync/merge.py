"""Three-way merge of sync contract 1 (``contracts/sync/spec.md`` section 9).

The merge applies the proposed side's changes (a device) onto the confirmed
side (the server) relative to their last common base. Every proposed change
that is not clearly compatible is withheld: the confirmed state stays and an
open case keeps the proposed alternative. Timestamps and local revisions play
no part; equality is canonical-byte equality (multiselect: multiset).
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard

from .canonical import ContractError, canonical_text, values_equal


KIND_ORDER = ("group", "inventory", "field", "option", "template", "item", "attachment")
CASE_ORDER = ("integrity", "creation", "deletion", "content", "number")
# Deleting a structural parent deletes the child. Checked in this order, so the inventory comes first.
PARENTS: dict[str, tuple[str, ...]] = {
    "field": ("inventory_id",), "option": ("field_id",), "item": ("inventory_id",),
    "attachment": ("inventory_id", "item_id", "field_id"),
}
IMMUTABLE: dict[str, tuple[str, ...]] = {
    "field": ("inventory_id", "field_type", "max_length"), "option": ("field_id",), "item": ("inventory_id",),
}
OPTION_TYPES = ("select", "multiselect")

# Documents are JSON objects whose members are checked at run time.
type Document = dict[str, Any]
type Path = tuple[str, ...]
type Unit = tuple[str, Path]


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


MISSING = _Missing()


@dataclass(frozen=True, slots=True)
class MergeResult:
    """The merged state (object ID to document) and the open cases, both in a deterministic order."""

    documents: dict[str, Document]
    cases: list[dict[str, Any]]


def _deleted(doc: Document | None) -> bool:
    return doc is not None and doc.get("deleted") is True


def _live(doc: Document | None) -> TypeGuard[Document]:
    return doc is not None and not _deleted(doc)


def _same(left: object, right: object, field_type: str | None = None) -> bool:
    if left is MISSING or right is MISSING:
        return left is right
    return values_equal(left, right, field_type)


def _cells(doc: Document | None) -> dict[str, Any]:
    cells = doc.get("cells") if _live(doc) else None
    return cells if isinstance(cells, dict) else {}


def _options(value: object) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {entry for entry in value if isinstance(entry, str)}
    return set()


class _Merge:
    def __init__(self, base: Mapping[str, Document], confirmed: Mapping[str, Document],
                 proposed: Mapping[str, Document]) -> None:
        ids = set(base) | set(confirmed) | set(proposed)
        # Absence is never a deletion: a side that lacks a known object left it unchanged.
        self.b = {i: base.get(i) for i in ids}
        self.c = {i: confirmed.get(i, base.get(i)) for i in ids}
        self.p = {i: proposed.get(i, base.get(i)) for i in ids}
        self.kinds = {i: self._kind(i) for i in ids}
        self.ids = sorted(ids, key=self._order)
        self.field_types = {
            i: doc["field_type"] for i in ids if self.kinds[i] == "field"
            for doc in (self.c[i], self.p[i], self.b[i]) if _live(doc) and isinstance(doc.get("field_type"), str)
        }
        self.merged: dict[str, Document] = {i: doc for i, doc in self.c.items() if doc is not None}
        self.withheld: dict[Unit, tuple[str, str]] = {}
        self.cases: dict[tuple[str, str], dict] = {}

    def _kind(self, object_id: str) -> str:
        for doc in (self.c[object_id], self.p[object_id], self.b[object_id]):
            if doc is not None:
                return str(doc.get("kind"))
        raise AssertionError(object_id)

    def _order(self, object_id: str) -> tuple[int, str]:
        kind = self.kinds[object_id]
        return (KIND_ORDER.index(kind) if kind in KIND_ORDER else len(KIND_ORDER)), object_id

    def ref(self, object_id: str) -> dict[str, str]:
        return {"kind": self.kinds.get(object_id, "unknown"), "id": object_id}

    # Case bookkeeping ---------------------------------------------------------------------------

    def case(self, kind: str, key: str, **members: Any) -> dict:
        entry = self.cases.setdefault((kind, key), {"kind": kind, **members, "withheld": []})
        return entry

    def withhold(self, unit: Unit, case_key: tuple[str, str]) -> None:
        object_id, path = unit
        # A withheld object already withholds all of its members.
        if unit in self.withheld or (object_id, ()) in self.withheld:
            return
        self.withheld[unit] = case_key
        entry = {"object": self.ref(object_id), "path": list(path)}
        value = self.value(self.p[object_id], path)
        if value is not MISSING:
            entry["proposed"] = value
        self.cases[case_key]["withheld"].append(entry)

    @staticmethod
    def value(doc: Document | None, path: Path) -> object:
        if not path:
            return MISSING if doc is None else doc
        if not _live(doc):
            return MISSING
        if path[0] == "cells":
            return _cells(doc).get(path[1], MISSING)
        return doc.get(path[0], MISSING)

    # Dependencies -------------------------------------------------------------------------------

    def parents(self, object_id: str) -> list[str]:
        for doc in (self.b[object_id], self.p[object_id], self.c[object_id]):
            if _live(doc):
                return [doc[key] for key in PARENTS.get(self.kinds[object_id], ()) if isinstance(doc.get(key), str)]
        return []

    def changes(self, side: dict[str, Document | None]) -> Iterator[tuple[Unit, str]]:
        """Yield the changes of one side as (unit, object the change depends on).

        A changed or new object depends on its structural parents and, for
        itself, on its own identity. A changed cell depends on its field and on
        options it newly selects; a changed ``group_id`` on the group it newly names.
        """
        for i in self.ids:
            doc, base = side[i], self.b[i]
            if not _live(doc) or (base is not None and canonical_text(doc) == canonical_text(base)):
                continue
            yield (i, ()), i
            for parent in self.parents(i):
                yield (i, ()), parent
            if self.kinds[i] == "inventory":
                group = doc.get("group_id")
                if isinstance(group, str) and group != self.value(base, ("group_id",)):
                    yield (i, ("group_id",)), group
            if self.kinds[i] == "item":
                cells, base_cells = _cells(doc), _cells(base)
                for field_id in sorted(set(cells) | set(base_cells)):
                    field_type = self.field_types.get(field_id)
                    new, old = cells.get(field_id, MISSING), base_cells.get(field_id, MISSING)
                    if _same(new, old, field_type):
                        continue
                    unit = (i, ("cells", field_id))
                    yield unit, field_id
                    if field_type in OPTION_TYPES:
                        for option in sorted(_options(new) - _options(old)):
                            yield unit, option

    @staticmethod
    def references(doc: Document | None) -> Iterator[tuple[Path, str]]:
        """Yield what a live document needs to stay live, as (path, object): its parents, group and cell fields.

        Attachments are left out: their deletion follows their cell (:meth:`attachments`).
        """
        if not _live(doc):
            return
        for key in PARENTS.get(str(doc.get("kind")), ()):
            if isinstance(doc.get(key), str):
                yield (), doc[key]
        if isinstance(doc.get("group_id"), str):
            yield ("group_id",), doc["group_id"]
        for field_id in sorted(_cells(doc)):
            yield ("cells", field_id), field_id

    def concurrently_deleted(self, side: dict[str, Document | None], object_id: str) -> bool:
        """Deleted on this side since the base while the other side still has it live."""
        other = self.p if side is self.c else self.c
        return (
            object_id in side and _deleted(side[object_id])
            and not _deleted(self.b[object_id]) and not _deleted(other[object_id])
        )

    def root(self, side: dict[str, Document | None], object_id: str) -> str:
        """The topmost structural ancestor (or the object itself) deleted concurrently on this side."""
        for parent in self.parents(object_id):
            if self.concurrently_deleted(side, parent):
                return self.root(side, parent)
        return object_id

    # Steps --------------------------------------------------------------------------------------

    def integrity(self) -> None:
        for i in self.ids:
            b, c, p = self.b[i], self.c[i], self.p[i]
            if p is None or (b is not None and canonical_text(p) == canonical_text(b)):
                continue
            reason = None
            if len({doc.get("kind") for doc in (b, c, p) if doc is not None}) > 1:
                reason = "kind-mismatch"
            elif _deleted(b) and _live(p):
                reason = "revived-tombstone"
            elif _live(p):
                reference = b if _live(b) else c if _live(c) else None
                if reference is not None:
                    kind = self.kinds[i]
                    if kind == "attachment":
                        changed = canonical_text(reference) != canonical_text(p)
                    else:
                        changed = any(
                            not _same(reference.get(key, MISSING), p.get(key, MISSING)) for key in IMMUTABLE.get(kind, ())
                        )
                    if changed:
                        reason = "immutable-member"
            if reason:
                key = ("integrity", i)
                self.case("integrity", i, object=self.ref(i), reason=reason)
                if c is not None:
                    self.cases[key]["confirmed"] = c
                self.withhold((i, ()), key)

    def deletions(self) -> None:
        # Proposed changes under objects the confirmed side deleted concurrently.
        for unit, target in list(self.changes(self.p)):
            if self.concurrently_deleted(self.c, target):
                root = self.root(self.c, target)
                self.case("deletion", root, root=self.ref(root), deleted_by="confirmed")
                self.withhold(unit, ("deletion", root))
        # What depends on a withheld object that is not live goes into the same case: applied alone, it
        # would name an object nobody else has. Parents come first in ``ids``, so one pass is enough.
        for unit, target in list(self.changes(self.p)):
            if (target, ()) in self.withheld and not _live(self.c[target]):
                self.withhold(unit, self.withheld[(target, ())])
        self.restorable()
        # Proposed deletions of objects the confirmed side changed or newly depends on.
        groups: dict[str, list[Unit]] = {}
        for i in self.ids:
            if self.concurrently_deleted(self.p, i):
                groups.setdefault(self.root(self.p, i), []).append((i, ()))
        if not groups:
            return
        member_of = {unit[0]: root for root, units in groups.items() for unit in units}
        for unit, target in self.changes(self.p):
            if target in member_of and unit[1]:
                groups[member_of[target]].append(unit)
        conflicts: dict[str, list[Unit]] = {}
        for unit, target in self.changes(self.c):
            if target in member_of:
                conflicts.setdefault(member_of[target], [])
                if unit not in conflicts[member_of[target]]:
                    conflicts[member_of[target]].append(unit)
        # What the confirmed side keeps, because its deletion or change is withheld, still needs what it names.
        while True:
            needed: dict[str, list[Unit]] = {}
            for i in self.ids:
                kept = (i, ()) in self.withheld or member_of.get(i) in conflicts
                for path, target in self.references(self.c[i]):
                    root = member_of.get(target)
                    if root is None or root in conflicts or not (kept or (i, path) in self.withheld):
                        continue
                    if (i, path) not in needed.setdefault(root, []):
                        needed[root].append((i, path))
            if not needed:
                break
            conflicts |= needed
        for root, units in groups.items():
            if root not in conflicts:
                continue
            key = ("deletion", root)
            self.case("deletion", root, root=self.ref(root), deleted_by="proposed")
            confirmed = []
            for object_id, path in conflicts[root]:
                entry = {"object": self.ref(object_id), "path": list(path)}
                value = self.value(self.c[object_id], path)
                if value is not MISSING:
                    entry["confirmed"] = value
                confirmed.append(entry)
            self.cases[key]["confirmed"] = confirmed
            for unit in units:
                self.withhold(unit, key)

    def restorable(self) -> None:
        """List what a confirmed deletion removed under each root, as the base held it, for a restore."""
        for (kind, root), case in self.cases.items():
            if kind != "deletion" or case.get("deleted_by") != "confirmed":
                continue
            subtree = {i for i in self.ids if self.concurrently_deleted(self.c, i) and self.root(self.c, i) == root}
            # An object the base lacks (compared states without a common base) has nothing to restore.
            deleted = [{"object": self.ref(i), "path": [], "base": self.b[i]} for i in subtree if self.b[i] is not None]
            for i in self.ids:
                c, b = self.c[i], self.b[i]
                if not _live(c) or not _live(b):
                    continue
                if self.kinds[i] == "item":
                    for field_id, value in _cells(b).items():
                        if field_id in subtree and field_id not in _cells(c):
                            deleted.append({"object": self.ref(i), "path": ["cells", field_id], "base": value})
                if self.kinds[i] == "inventory" and b.get("group_id") in subtree and c.get("group_id") is None:
                    deleted.append({"object": self.ref(i), "path": ["group_id"], "base": b["group_id"]})
            case["deleted"] = deleted

    def apply(self) -> None:
        for i in self.ids:
            b, c, p = self.b[i], self.c[i], self.p[i]
            if (i, ()) in self.withheld or p is None or (b is not None and canonical_text(p) == canonical_text(b)):
                continue
            if _deleted(p):
                if _live(c) and b is not None and canonical_text(c) != canonical_text(b):
                    raise AssertionError(f"Unchecked deletion of changed object {i}.")
                self.merged[i] = p
            elif b is None:
                p = self.without_withheld(i, p)
                if c is None:
                    self.merged[i] = p
                elif not self.documents_equal(self.with_mark(c, p), self.with_mark(p, c)):
                    self.case("creation", i, object=self.ref(i), confirmed=c)
                    self.withhold((i, ()), ("creation", i))
            elif _deleted(c):
                raise AssertionError(f"Unchecked change of deleted object {i}.")
            else:
                self.merged[i] = self.members(i, b, c, p)

    def without_withheld(self, object_id: str, doc: Document) -> Document:
        """A new object's document without its withheld group and cells."""
        if (object_id, ("group_id",)) in self.withheld:
            doc = {**doc, "group_id": None}
        if any((object_id, ("cells", field_id)) in self.withheld for field_id in _cells(doc)):
            doc = {**doc, "cells": {
                field_id: value for field_id, value in _cells(doc).items()
                if (object_id, ("cells", field_id)) not in self.withheld
            }}
        return doc

    def members(self, object_id: str, b: Document, c: Document, p: Document) -> Document:
        kind = self.kinds[object_id]
        result: Document = {}
        for key in sorted(set(b) | set(c) | set(p)):
            if kind == "item" and key == "cells":
                result[key] = self.cell_members(object_id, _cells(b), _cells(c), _cells(p))
                continue
            values = b.get(key, MISSING), c.get(key, MISSING), p.get(key, MISSING)
            if kind == "field" and key == "last_assigned_id" and all(isinstance(v, int) for v in values[1:]):
                # The high-water mark only grows; both sides' assignments stay reserved.
                result[key] = max(values[1], values[2])
                continue
            chosen = self.three_way(object_id, (key,), *values)
            if chosen is not MISSING:
                result[key] = chosen
        return result

    def cell_members(self, object_id: str, b: dict, c: dict, p: dict) -> dict:
        cells = {}
        for field_id in sorted(set(b) | set(c) | set(p)):
            values = b.get(field_id, MISSING), c.get(field_id, MISSING), p.get(field_id, MISSING)
            chosen = self.three_way(object_id, ("cells", field_id), *values, self.field_types.get(field_id))
            if chosen is not MISSING:
                cells[field_id] = chosen
        return cells

    def three_way(self, object_id: str, path: Path, b: object, c: object, p: object,
                  field_type: str | None = None) -> object:
        if (object_id, path) in self.withheld or _same(c, p, field_type) or _same(p, b, field_type):
            return c
        if _same(c, b, field_type):
            return p
        entry = {"path": list(path)}
        for side, value in (("base", b), ("confirmed", c), ("proposed", p)):
            if value is not MISSING:
                entry[side] = value
        self.case("content", object_id, object=self.ref(object_id), members=[])
        self.cases[("content", object_id)]["members"].append(entry)
        self.withheld[(object_id, path)] = ("content", object_id)
        return c

    def documents_equal(self, left: Document, right: Document) -> bool:
        if set(left) != set(right):
            return False
        for key in left:
            if key == "cells" and isinstance(left[key], dict) and isinstance(right[key], dict):
                if set(left[key]) != set(right[key]) or not all(
                    _same(value, right[key][field_id], self.field_types.get(field_id))
                    for field_id, value in left[key].items()
                ):
                    return False
            elif not _same(left[key], right[key]):
                return False
        return True

    def numbers(self) -> None:
        for field_id in self.ids:
            field = self.merged.get(field_id)
            if self.kinds[field_id] != "field" or not _live(field) or field.get("field_type") != "id":
                continue
            holders: dict[str, list[str]] = {}
            for i in self.ids:
                if self.kinds[i] == "item" and _live(self.merged.get(i)):
                    number = _cells(self.merged[i]).get(field_id, MISSING)
                    if not isinstance(number, bool) and isinstance(number, (int, float)):
                        holders.setdefault(canonical_text(number), []).append(i)
            for text, items in holders.items():
                if len(items) < 2:
                    continue
                for i in items:
                    proposed = _cells(self.p[i]).get(field_id, MISSING)
                    if _same(proposed, _cells(self.b[i]).get(field_id, MISSING)) or not _same(
                        proposed, _cells(self.merged[i])[field_id]
                    ):
                        continue  # Not assigned by the proposed side.
                    unit = (i, ()) if self.b[i] is None else (i, ("cells", field_id))
                    entry = self.case("number", i, object=self.ref(i), collisions=[])
                    entry["collisions"].append({
                        "field_id": field_id, "number": proposed,
                        "holders": [other for other in items if other != i],
                    })
                    self.withhold(unit, ("number", i))
                    if unit[1]:
                        self.merged[i] = {**self.merged[i], "cells": {
                            **{k: v for k, v in _cells(self.merged[i]).items() if k != field_id},
                            **({field_id: _cells(self.c[i])[field_id]} if field_id in _cells(self.c[i]) else {}),
                        }}

    def attachments(self) -> None:
        """Withhold proposed attachment changes whose cell or item change was withheld."""
        for i in self.ids:
            if self.kinds[i] != "attachment" or (i, ()) in self.withheld:
                continue
            p, b = self.p[i], self.b[i]
            if p is None or (b is not None and canonical_text(p) == canonical_text(b)):
                continue
            source = p if _live(p) else b
            if not _live(source):
                continue
            item_id, field_id = source.get("item_id"), source.get("field_id")
            for unit in ((item_id, ()), (item_id, ("cells", field_id))):
                if unit in self.withheld:
                    self.withhold((i, ()), self.withheld[unit])
                    break

    @staticmethod
    def with_mark(doc: Document, other: Document | None) -> Document:
        """A field with the larger high-water mark of two documents, so both sides' numbers stay reserved."""
        marks = [side.get("last_assigned_id") if _live(side) else None for side in (doc, other)]
        if doc.get("kind") != "field" or not all(isinstance(mark, int) for mark in marks) or marks[0] >= marks[1]:
            return doc
        return {**doc, "last_assigned_id": marks[1]}

    def raise_marks(self) -> None:
        """Keep the high-water marks at or above every number assigned since the base, so no later number is a
        duplicate."""
        fields = [i for i in self.ids if self.kinds[i] == "field" and _live(self.merged.get(i))
                  and self.merged[i].get("field_type") == "id"]
        for i in self.ids:
            if not fields or self.kinds[i] != "item" or not _live(self.merged.get(i)):
                continue
            cells, before = _cells(self.merged[i]), _cells(self.b[i])
            for field_id in fields:
                number = cells.get(field_id)
                if (
                    isinstance(number, int) and not isinstance(number, bool) and number != before.get(field_id)
                    and number > self.merged[field_id]["last_assigned_id"]
                ):
                    self.merged[field_id] = {**self.merged[field_id], "last_assigned_id": number}

    def finish(self) -> MergeResult:
        for (object_id, path) in self.withheld:
            if not path:
                if self.c[object_id] is None:
                    self.merged.pop(object_id, None)
                else:
                    self.merged[object_id] = self.c[object_id]
        for i in self.ids:
            # Neither a withheld field nor one both sides created conflicts in its mark (:meth:`members`).
            c, p = self.c[i], self.p[i]
            if self.kinds[i] == "field" and _live(c) and _live(p) and (self.b[i] is None or (i, ()) in self.withheld):
                self.merged[i] = self.with_mark(c, p)
        self.raise_marks()
        self.check()
        cases = sorted(self.cases.values(), key=lambda case: (CASE_ORDER.index(case["kind"]), self._case_id(case)))
        for case in cases:
            case["withheld"].sort(key=lambda unit: (self._order(unit["object"]["id"]), unit["path"]))
            for key in ("confirmed", "deleted"):
                if isinstance(case.get(key), list):
                    case[key].sort(key=lambda unit: (self._order(unit["object"]["id"]), unit["path"]))
        documents = {i: self.merged[i] for i in self.ids if i in self.merged}
        return MergeResult(documents, cases)

    @staticmethod
    def _case_id(case: dict) -> str:
        return (case.get("root") or case.get("object"))["id"]

    def check(self) -> None:
        """Fail loudly if the merged state references a deleted object; a bug, never data."""
        for i, doc in self.merged.items():
            if not _live(doc):
                continue
            references = [doc[key] for key in PARENTS.get(self.kinds[i], ()) if isinstance(doc.get(key), str)]
            if self.kinds[i] == "inventory" and isinstance(doc.get("group_id"), str):
                references.append(doc["group_id"])
            references += list(_cells(doc))
            for field_id, value in _cells(doc).items():
                if self.field_types.get(field_id) == "attachment":
                    references += sorted(_options(value))
            for reference in references:
                if _deleted(self.merged.get(reference)):
                    raise ContractError("inconsistent-merge", f"{i} references deleted {reference}.")


def changes_below(root: str, before: Mapping[str, Document], changed: Mapping[str, Document]) -> bool:
    """Whether a change depends on an object or on something it is a structural ancestor of (spec section 9.3).

    Args:
        root: The object ID, for example the root of a withheld deletion.
        before: The confirmed state before the change, by object ID.
        changed: The changed documents by object ID.
    """
    sides = _Merge({i: before[i] for i in changed if i in before}, changed, {})
    pending = {target for _, target in sides.changes(sides.c)}
    seen: set[str] = set()
    while pending:
        object_id = pending.pop()
        if object_id == root:
            return True
        seen.add(object_id)
        doc = changed.get(object_id, before.get(object_id))
        if _live(doc):
            pending |= {doc[key] for key in PARENTS.get(str(doc.get("kind")), ()) if isinstance(doc.get(key), str)} - seen
    return False


def merge(base: Mapping[str, Document], confirmed: Mapping[str, Document],
          proposed: Mapping[str, Document]) -> MergeResult:
    """Merge the proposed changes onto the confirmed state relative to the base.

    Args:
        base: The last state both sides confirmed, by object ID.
        confirmed: The confirmed (server) state. Objects it lacks are unchanged.
        proposed: The proposed (device) state. Objects it lacks are unchanged.

    Returns:
        The merged documents and the open cases. Withheld proposed changes
        keep the confirmed state and are listed in their case.

    Raises:
        ContractError: ``inconsistent-merge`` if the result would reference a
            deleted object (an implementation error, not a data condition).
    """
    state = _Merge(base, confirmed, proposed)
    state.integrity()
    state.deletions()
    state.apply()
    state.numbers()
    state.attachments()
    return state.finish()
