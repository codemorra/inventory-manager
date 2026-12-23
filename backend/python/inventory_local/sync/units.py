"""Batch units: changes that travel in one batch together, and which deletions may go out.

The server refuses a batch after which a live object refers to a deleted one (contract section 9.6),
and a refused batch pauses the binding. A deletion is therefore sent only when no live confirmed
object outside its unit still refers to it (``deletion_units``).
"""

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from sqlalchemy.engine import Connection

from inventory_domain.sync.canonical import canonical_text
from inventory_domain.sync.projection import Document

from . import state
from .apply import differing_base

PARENTS = ("inventory_id", "field_id", "item_id")


@dataclass(slots=True)
class Entry:
    mark: state.Mark
    document: Document
    override: Document | None
    # Documents of objects the change does not touch, sent as overrides: prior documents of the
    # objects it references (``state.keep_prior``) and, with a deletion, of the ones unseen here.
    dependencies: dict[str, Document] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.mark.object_id

    def size(self) -> int:
        overrides = ([] if self.override is None else [self.override]) + list(self.dependencies.values())
        return len(canonical_text(self.document)) + sum(len(canonical_text(doc)) for doc in overrides)


@dataclass(slots=True)
class Unit:
    entries: list[Entry] = field(default_factory=list)
    # Live changes that must be in the same batch: they remove references to what this unit deletes.
    needs: set[str] = field(default_factory=set)

    def objects(self) -> int:
        return sum(1 + (entry.override is not None) + len(entry.dependencies) for entry in self.entries)

    def size(self) -> int:
        return sum(entry.size() for entry in self.entries)

    def fits(self, objects: int, size: int) -> bool:
        return self.objects() <= objects and self.size() <= size


def _needed_by(document: Document) -> set[str]:
    """The IDs that must stay live while ``document`` is: parents, group, cell fields and the entries of
    list cells (attachments; option IDs too, whose deletion a cell survives)."""
    found = {document[key] for key in (*PARENTS, "group_id") if isinstance(document.get(key), str)}
    cells = document.get("cells")
    if isinstance(cells, dict):
        found.update(cells)
        for value in cells.values():
            if isinstance(value, list):
                found.update(entry for entry in value if isinstance(entry, str))
    return found


def _without(document: Document, deleted: Collection[str]) -> Document:
    """The confirmed document as this device knew it when it deleted ``deleted``: absent below a deleted
    parent, else without its cells of deleted fields and its deleted group."""
    if any(document.get(key) in deleted for key in PARENTS):
        return {"kind": document["kind"], "id": document["id"], "absent": True}
    known = dict(document)
    if document.get("group_id") in deleted:
        known["group_id"] = None
    if isinstance(document.get("cells"), dict):
        known["cells"] = {key: value for key, value in document["cells"].items() if key not in deleted}
    return known


def _root(document: Document | None, confirmed: Mapping[str, Document]) -> str | None:
    """The topmost deleted object above a deleted one, by its confirmed document."""
    if document is None:
        return None
    for key in ("inventory_id", "item_id", "field_id"):
        parent = document.get(key)
        if parent in confirmed:
            return _root(confirmed[parent], confirmed) or parent
    return None


def _split(entries: list[Entry], root: str, confirmed: Mapping[str, Document]) -> list[Unit]:
    """The parts of a deletion larger than one batch that go out next; the others follow once these are
    confirmed. Rows (with their attachments) go first, objects changed elsewhere before all others: if
    the server keeps one of them, the rest of the deletion is withdrawn instead of carried out."""
    rows = {entry.id: Unit([entry]) for entry in entries if entry.mark.kind == "item"}
    parts = list(rows.values())
    for entry in entries:
        if entry.mark.kind == "attachment":
            row = rows.get(confirmed.get(entry.id, {}).get("item_id", ""))
            if row is not None:
                row.entries.append(entry)
            else:
                parts.append(Unit([entry]))
    for kind in ("option", "field"):
        parts = parts or [Unit([entry]) for entry in entries if entry.mark.kind == kind and entry.id != root]
    changed = [part for part in parts if any(entry.override is not None for entry in part.entries)]
    return changed or parts or [Unit(entries)]


def deletion_units(
    connection: Connection, deletions: list[Entry], live: Mapping[str, Document], supported: Collection[str],
    limit_objects: int, limit_size: int,
) -> tuple[list[Unit], list[Entry]]:
    """Which deletions may go into the next batch, children first.

    A deleted object and everything deleted under it form one unit, split only when it exceeds a batch.
    For every live confirmed object outside the unit that still refers to a deleted one:

    - its pending change (in ``live``) removes the reference: both must be in the same batch;
    - another pending change of it exists (held back, or its own deletion): the unit waits;
    - it has no pending change, but its local version differs: the server kept it against this
      device's proposal (a case), so the whole deletion is withdrawn;
    - this device had not seen it when it deleted: its base without the reference is sent along, so the
      server opens a ``deletion`` case.

    Args:
        deletions: The proposed tombstones.
        live: The proposed live documents of the same build by ID.

    Returns:
        The units and the withdrawn deletions, which the caller returns to the confirmed state.
    """
    if not deletions:
        return [], []
    deleted = {entry.id for entry in deletions}
    confirmed: dict[str, Document] = {}
    referring: dict[str, list[Document]] = {}
    for text in connection.exec_driver_sql("SELECT document FROM sync_base WHERE deleted = 0").scalars():
        document = json.loads(text)
        if document["id"] in deleted:
            confirmed[document["id"]] = document
        for object_id in _needed_by(document) & deleted:
            referring.setdefault(object_id, []).append(document)

    trees: dict[str, list[Entry]] = {}
    for entry in deletions:
        trees.setdefault(_root(confirmed.get(entry.id), confirmed) or entry.id, []).append(entry)
    kinds = {entry.id: entry.mark.kind for entry in deletions}
    units: list[Unit] = []
    withdrawn: list[Entry] = []
    given_up: set[str] = set()
    for root in sorted(trees, key=lambda object_id: (-state.KINDS.index(kinds[object_id]), object_id)):
        tree = trees[root]
        members = {entry.id for entry in tree}
        waiting: set[str] = set()
        needs: dict[str, set[str]] = {}
        unseen: dict[str, dict[str, Document]] = {}
        withdraw = False
        for entry in tree:
            # A cell survives the deletion of an option it names.
            for holder in referring.get(entry.id, []) if entry.mark.kind != "option" else []:
                holder_id = holder["id"]
                if holder_id in members:
                    continue
                if holder_id in given_up:
                    withdraw = True
                elif state.mark(connection, holder["kind"], holder_id) is not None:
                    if holder_id in live and entry.id not in _needed_by(live[holder_id]):
                        needs.setdefault(entry.id, set()).add(holder_id)
                    else:
                        waiting.add(entry.id)
                elif entry.mark.kind == "attachment" or differing_base(connection, holder["kind"], holder_id, supported)[0]:
                    withdraw = True
                else:
                    unseen.setdefault(entry.id, {})[holder_id] = _without(holder, deleted)
        if withdraw:
            withdrawn += tree
            given_up |= members
            continue
        whole = Unit(tree)
        # One place is kept for an unseen object: a single one is enough for the case.
        parts = [whole] if whole.fits(limit_objects - bool(unseen), limit_size) else _split(tree, root, confirmed)
        for part in parts:
            if any(entry.id in waiting for entry in part.entries):
                continue
            for entry in part.entries:
                part.needs |= needs.get(entry.id, set())
                for holder_id, known in unseen.get(entry.id, {}).items():
                    room = limit_objects - part.objects(), limit_size - part.size()
                    if room[0] < 1 or room[1] < len(canonical_text(known)):
                        break
                    entry.dependencies.setdefault(holder_id, known)
            units.append(part)
    return units, withdrawn
