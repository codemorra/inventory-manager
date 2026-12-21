"""Verify the server adapter of the domain ports on SQLite and PostgreSQL, against the Local adapter."""

import shutil
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Barrier

from inventory_domain.editor import save_draft
from inventory_local.sqlite import SqliteStore
from inventory_domain.attachments import discard_attachment, get_attachment, stage_attachment
from inventory_domain.cells import CellInput
from inventory_domain.errors import DomainError
from inventory_domain.deletion import delete_field, delete_inventory
from inventory_domain.fields import create_field, update_field
from inventory_domain.groups import create_group, delete_group, rename_group
from inventory_domain.inventories import create_inventory, update_inventory
from inventory_domain.items import create_item, delete_item, save_table, update_item
from inventory_domain.views import list_views, read_view, update_view
from inventory_domain.options import create_option, delete_option, rename_option
from inventory_domain.records import Group, Inventory, Option, Template
from inventory_domain.templates import create_template, delete_template, instantiate_template, update_template
from sqlalchemy import insert, select

from inventory_server.database import prepare_database, write_connection
from inventory_server.files import FileError
from inventory_server.schema import file_instances, file_references
from inventory_server.persistence import ServerStore
from inventory_server.root import ServerPaths
from inventory_server.store import GenerationChanged, UnknownAccount

from parity import (
    FIXTURE_DATABASE, copy_into_server, deterministic, dump, local_store, observe, read_everything, revisions,
)
from server_dialects import PostgresDatabase, SqliteDatabase, add_account, new_id, requires_postgresql

STAMP = "2026-01-01T00:00:00.000Z"
STAGED_FILES = range(1, 5)


def staged_hash(number: int) -> str:
    return f"{number:02x}" * 32


def store_originals(engine, account: str) -> None:
    """Record the originals the staged test files refer to as published, as an upload would."""
    with write_connection(engine) as connection, connection.begin():
        for number in STAGED_FILES:
            connection.execute(insert(file_instances).values(
                account_id=account, id=new_id(), sha256=staged_hash(number), byte_size=10 * number, state="published",
                created_at=STAMP,
            ))


def group_inventory_template_operations() -> list:
    """Domain operations over groups, inventories and templates, incl. refusals and no-op changes."""
    # Non-ASCII names pin the byte order of listings: "Zebra" < "apple" < "Ärger".
    return [
        lambda tx: create_group(tx, {"name": "apple"}),
        lambda tx: create_group(tx, {"name": "Zebra"}),
        lambda tx: create_group(tx, {"name": "Ärger"}),
        lambda tx: tx.groups.list(),
        lambda tx: rename_group(tx, "00000000-0000-4000-8000-000000000001", {"name": "pear"}),
        lambda tx: rename_group(tx, "00000000-0000-4000-8000-000000000001", {"name": "pear"}),
        lambda tx: rename_group(tx, "00000000-0000-4000-8000-000000000999", {"name": "x"}),
        lambda tx: create_inventory(tx, {"name": "Tools", "description": None, "group_id": "00000000-0000-4000-8000-000000000001"}),
        lambda tx: create_inventory(tx, {"name": "Zoo", "description": "animals", "group_id": None}),
        lambda tx: create_inventory(tx, {"name": "Ölfässer", "description": None, "group_id": "00000000-0000-4000-8000-000000000999"}),
        lambda tx: create_inventory(tx, {"name": "ärmel", "description": None, "group_id": None}),
        lambda tx: tx.inventories.list(),
        lambda tx: update_inventory(tx, "00000000-0000-4000-8000-000000000004", {"name": "Tools", "description": None}),
        lambda tx: update_inventory(tx, "00000000-0000-4000-8000-000000000004", {"name": "Toolbox"}),
        lambda tx: update_inventory(tx, "00000000-0000-4000-8000-000000000004", {"group_id": "00000000-0000-4000-8000-000000000002"}),
        lambda tx: update_inventory(tx, "00000000-0000-4000-8000-000000000004", {"group_id": None, "description": "x"}),
        lambda tx: tx.inventories.claim_configuration("00000000-0000-4000-8000-000000000004", 4, 2**53 - 1, "2026-01-01T01:00:00.000Z"),
        lambda tx: tx.inventories.claim_configuration("00000000-0000-4000-8000-000000000004", 4, 2**53 - 1, "2026-01-01T01:00:00.000Z"),
        lambda tx: tx.inventories.claim_configuration("00000000-0000-4000-8000-000000000004", 5, 5, "2026-01-01T01:00:00.000Z"),
        lambda tx: tx.inventories.get("00000000-0000-4000-8000-000000000004"),
        lambda tx: delete_group(tx, "00000000-0000-4000-8000-000000000001"),
        lambda tx: delete_group(tx, "00000000-0000-4000-8000-000000000001"),
        lambda tx: tx.groups.list(),
        lambda tx: tx.inventories.list(),
        lambda tx: tx.inventories.tombstone("00000000-0000-4000-8000-000000000005", "2026-01-01T02:00:00.000Z"),
        lambda tx: tx.inventories.get("00000000-0000-4000-8000-000000000005"),
        lambda tx: tx.inventories.list(),
        lambda tx: create_template(tx, {"name": "b", "description": None, "fields": []}),
        lambda tx: create_template(tx, {"name": "Ä", "description": "d", "fields": [{"name": "Size", "field_type": "number", "max_length": None, "is_required": True, "is_sortable": True, "reuse_deleted_ids": False, "options": []}]}),
        lambda tx: create_template(tx, {"name": "B", "description": None, "fields": []}),
        lambda tx: tx.templates.list(),
        lambda tx: update_template(tx, "00000000-0000-4000-8000-000000000011", {"name": "b2", "expected_revision": 1}),
        lambda tx: update_template(tx, "00000000-0000-4000-8000-000000000011", {"name": "b3", "expected_revision": 1}),
        lambda tx: delete_template(tx, "00000000-0000-4000-8000-000000000011", 2),
        lambda tx: tx.templates.get("00000000-0000-4000-8000-000000000011"),
        lambda tx: tx.templates.list(),
    ]


def field(name: str, field_type: str, *options: str, **flags) -> dict:
    return {
        "name": name, "field_type": field_type, "max_length": None, "options": [{"name": option} for option in options],
        "is_required": False, "is_sortable": True, "reuse_deleted_ids": False, **flags,
    }


def field_option_operations() -> list:
    """Fields and options through the domain services and the repositories, incl. every configuration trigger case."""
    s: dict = {}

    def keep(name, value):
        s[name] = value
        return value

    return [
        lambda tx: keep("inv", create_inventory(tx, {"name": "Inv", "description": None, "group_id": None})),
        lambda tx: keep("other", create_inventory(tx, {"name": "Other", "description": None, "group_id": None})),
        lambda tx: keep("text", create_field(tx, s["inv"].id, field("Name", "text"))),
        lambda tx: keep("kind", create_field(tx, s["inv"].id, field("Kind", "select", "b", "Ä", "a"))),
        lambda tx: keep("tags", create_field(tx, s["inv"].id, field("Tags", "multiselect", "x"))),
        lambda tx: keep("number", create_field(tx, s["inv"].id, field("Qty", "number", is_required=True))),
        lambda tx: keep("foreign", create_field(tx, s["other"].id, field("Foreign", "text"))),
        lambda tx: revisions(tx),
        lambda tx: tx.fields.list(s["inv"].id),
        lambda tx: tx.fields.get(s["inv"].id, s["foreign"].id),
        lambda tx: tx.fields.get(s["other"].id, s["foreign"].id),
        lambda tx: tx.fields.next_position(s["inv"].id),
        lambda tx: update_field(tx, s["inv"].id, s["text"].id, {"name": "Name"}),
        lambda tx: update_field(tx, s["inv"].id, s["text"].id, {"name": "Title", "is_required": True}),
        lambda tx: update_field(tx, s["inv"].id, s["number"].id, {"position": 0}),
        lambda tx: update_field(tx, s["inv"].id, s["number"].id, {"reuse_deleted_ids": True}),
        lambda tx: update_field(tx, s["inv"].id, "00000000-0000-4000-8000-00000000ffff", {"name": "x"}),
        lambda tx: tx.fields.update(s["inv"].id, s["text"].id, {"name": "Title"}, "2026-01-01T03:00:00.000Z"),
        lambda tx: tx.fields.list(s["inv"].id),
        lambda tx: revisions(tx),
        lambda tx: keep("extra", create_option(tx, s["inv"].id, s["kind"].id, {"name": "c"})),
        lambda tx: create_option(tx, s["inv"].id, s["text"].id, {"name": "no"}),
        lambda tx: rename_option(tx, s["inv"].id, s["kind"].id, s["extra"].id, {"name": "c"}),
        lambda tx: rename_option(tx, s["inv"].id, s["kind"].id, s["extra"].id, {"name": "C"}),
        lambda tx: tx.options.rename(s["kind"].id, s["extra"].id, "C", "2026-01-01T03:30:00.000Z"),
        lambda tx: delete_option(tx, s["inv"].id, s["kind"].id, s["extra"].id),
        lambda tx: delete_option(tx, s["inv"].id, s["kind"].id, s["extra"].id),
        lambda tx: tx.options.create(
            Option("00000000-0000-4000-8000-0000000000a1", s["kind"].id, "legacy", 9, "2026-01-01T04:00:00.000Z", "2026-01-01T04:00:00.000Z"),
            deleted_at="2026-01-01T04:00:00.000Z",
        ),
        lambda tx: tx.options.history(s["inv"].id),
        lambda tx: tx.options.list(s["kind"].id),
        lambda tx: tx.options.next_position(s["kind"].id),
        lambda tx: revisions(tx),
        lambda tx: tx.fields.set_last_assigned_id(s["number"].id, 7),
        lambda tx: tx.fields.set_last_assigned_id(s["number"].id, 9, "2026-01-01T05:00:00.000Z"),
        lambda tx: tx.fields.get(s["inv"].id, s["number"].id),
        lambda tx: revisions(tx),
        lambda tx: tx.fields.all_ids(s["inv"].id),
        lambda tx: tx.fields.tombstone(s["inv"].id, s["text"].id, "2026-01-01T06:00:00.000Z"),
        lambda tx: tx.fields.tombstone(s["inv"].id, s["text"].id, "2026-01-01T06:00:01.000Z"),
        lambda tx: tx.options.tombstone_for_field(s["tags"].id, "2026-01-01T06:30:00.000Z"),
        lambda tx: tx.options.tombstone_for_field(s["tags"].id, "2026-01-01T06:30:01.000Z"),
        lambda tx: revisions(tx),
        lambda tx: tx.inventories.tombstone(s["inv"].id, "2026-01-01T07:00:00.000Z"),
        lambda tx: tx.fields.tombstone_all(s["inv"].id, "2026-01-01T07:00:01.000Z"),
        lambda tx: tx.fields.tombstone_all(s["inv"].id, "2026-01-01T07:00:02.000Z"),
        lambda tx: tx.fields.all_ids(s["inv"].id),
        lambda tx: revisions(tx),
        lambda tx: tx.fields.list(s["other"].id),
    ]


def item_file_view_operations() -> list:
    """Rows, cells, automatic IDs, table batches, file claims, views and cascading deletions."""
    s: dict = {}

    def keep(name, value):
        s[name] = value
        return value

    def cells(**named: object) -> list[CellInput]:
        return [CellInput(s[name].id, value) for name, value in named.items()]

    def file_id(number: int) -> str:
        return f"00000000-0000-4000-8000-0000000b{number:04d}"

    def stage(number: int):
        return lambda tx: stage_attachment(
            tx, s["inv"].id, s["file"].id, file_id(number), f"f{number}.txt", "text/plain", 10 * number, staged_hash(number)
        )

    return [
        lambda tx: keep("inv", create_inventory(tx, {"name": "Stock", "description": None, "group_id": None})),
        lambda tx: keep("title", create_field(tx, s["inv"].id, field("Title", "text"))),
        lambda tx: keep("qty", create_field(tx, s["inv"].id, field("Qty", "number"))),
        lambda tx: keep("no", create_field(tx, s["inv"].id, field("No", "id", reuse_deleted_ids=True))),
        lambda tx: keep("file", create_field(tx, s["inv"].id, field("File", "attachment"))),
        lambda tx: keep("a", create_item(tx, s["inv"].id, cells(title="alpha", qty=1.5))),
        lambda tx: keep("b", create_item(tx, s["inv"].id, cells(title="Ärger", qty=2))),
        lambda tx: keep("c", create_item(tx, s["inv"].id, cells(title="gamma"))),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: tx.items.revisions(s["inv"].id) == {item.id: item.revision for item in tx.items.list(s["inv"].id)},
        lambda tx: update_item(tx, s["inv"].id, s["b"].id, {"values": cells(title="beta"), "expected_revision": 9}),
        lambda tx: update_item(tx, s["inv"].id, s["b"].id, {"values": cells(title="beta", qty=3), "expected_revision": 1}),
        lambda tx: delete_item(tx, s["inv"].id, s["a"].id, 1),
        lambda tx: delete_item(tx, s["inv"].id, s["a"].id, 1),
        lambda tx: tx.items.assigned_numbers(s["no"].id),
        lambda tx: keep("d", create_item(tx, s["inv"].id, cells(title="delta"))),
        lambda tx: tx.items.assigned_numbers(s["no"].id),
        lambda tx: tx.fields.get(s["inv"].id, s["no"].id),
        lambda tx: keep("no2", create_field(tx, s["inv"].id, field("Second", "id"))),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: tx.items.ids_by_creation(s["inv"].id),
        lambda tx: save_table(tx, s["inv"].id, {
            "expected_configuration_revision": 99, "items": [], "new_items": [],
        }),
        lambda tx: save_table(tx, s["inv"].id, {
            "expected_configuration_revision": tx.inventories.get(s["inv"].id).configuration_revision,
            "items": [{"item_id": s["c"].id, "expected_revision": s["c"].revision + 1, "values": cells(title="gamma2", qty=7)}],
            "new_items": [{"values": cells(title="new1")}, {"values": cells(title="new2", qty=0)}],
        }),
        lambda tx: save_table(tx, s["inv"].id, {
            "expected_configuration_revision": tx.inventories.get(s["inv"].id).configuration_revision,
            "items": [{"item_id": s["c"].id, "expected_revision": 1, "values": cells(title="stale")}],
            "new_items": [{"values": cells(title="never saved")}],
        }),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: save_table(tx, s["inv"].id, {
            "expected_configuration_revision": tx.inventories.get(s["inv"].id).configuration_revision,
            "items": [],
            "new_items": [{"values": cells(title="last")}],
            "order": [
                {"new_item_index": 0},
                *({"item_id": item_id, "expected_revision": revision} for item_id, revision in sorted(tx.items.revisions(s["inv"].id).items(), reverse=True)),
            ],
        }),
        lambda tx: [item.id for item in tx.items.list(s["inv"].id)],
        stage(1), stage(2), stage(3),
        lambda tx: get_attachment(tx, s["inv"].id, s["file"].id, file_id(1)),
        lambda tx: tx.attachments.for_inventory(s["inv"].id),
        lambda tx: update_item(tx, s["inv"].id, s["b"].id, {
            "values": cells(title="beta", qty=3, file=[file_id(2), file_id(1)]), "expected_revision": 2,
        }),
        lambda tx: update_item(tx, s["inv"].id, s["d"].id, {
            "values": cells(title="delta", file=[file_id(2)]), "expected_revision": tx.items.get(s["inv"].id, s["d"].id).revision,
        }),
        lambda tx: tx.attachments.claimed_by(s["b"].id),
        lambda tx: discard_attachment(tx, s["inv"].id, s["file"].id, file_id(2)),
        lambda tx: discard_attachment(tx, s["inv"].id, s["file"].id, file_id(3)),
        lambda tx: update_item(tx, s["inv"].id, s["b"].id, {
            "values": cells(title="beta", qty=3, file=[file_id(1)]), "expected_revision": tx.items.get(s["inv"].id, s["b"].id).revision,
        }),
        # Saving again with the file already bound keeps it and leaves its timestamp alone.
        lambda tx: update_item(tx, s["inv"].id, s["b"].id, {
            "values": cells(title="beta", qty=3, file=[file_id(1)]), "expected_revision": tx.items.get(s["inv"].id, s["b"].id).revision,
        }),
        lambda tx: tx.attachments.get(s["inv"].id, s["file"].id, file_id(1)),
        lambda tx: tx.attachments.unpurged_deleted(),
        lambda tx: tx.attachments.mark_purged(file_id(3)),
        lambda tx: tx.attachments.unpurged_deleted(),
        lambda tx: (tx.attachments.known(file_id(3)), tx.attachments.known(file_id(99))),
        lambda tx: tx.attachments.get(s["inv"].id, s["file"].id, file_id(3)),
        lambda tx: stage(4)(tx),
        lambda tx: tx.attachments.expire_unclaimed("2000-01-01T00:00:00.000Z", "2026-01-01T08:00:00.000Z"),
        lambda tx: tx.attachments.expire_unclaimed("2100-01-01T00:00:00.000Z", "2026-01-01T08:00:01.000Z"),
        lambda tx: tx.attachments.for_inventory(s["inv"].id),
        lambda tx: read_view(tx, s["inv"].id),
        lambda tx: update_view(tx, s["inv"].id, {"expected_revision": 0, "preferences": {"version": 1, "sort": None, "hidden": [], "widths": {}}}),
        lambda tx: update_view(tx, s["inv"].id, {"expected_revision": 0, "preferences": {"version": 1, "sort": None, "hidden": [], "widths": {}}}),
        lambda tx: update_view(tx, s["inv"].id, {"expected_revision": 1, "preferences": {"version": 1, "sort": {"field_id": s["qty"].id, "direction": "desc"}, "hidden": [s["no"].id], "widths": {}}}),
        lambda tx: list_views(tx),
        lambda tx: tx.views.get(s["inv"].id),
        lambda tx: delete_field(tx, s["inv"].id, s["qty"].id),
        lambda tx: delete_field(tx, s["inv"].id, s["file"].id),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: dump(tx),
        lambda tx: delete_inventory(tx, s["inv"].id),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: list_views(tx),
        lambda tx: dump(tx),
    ]


def numbering_operations() -> list:
    """Automatic IDs with and without reuse, backfill over deleted rows, high-water marks and exhaustion."""
    s: dict = {}

    def keep(name, value):
        s[name] = value
        return value

    def row(title: str):
        return lambda tx: create_item(tx, s["inv"].id, [CellInput(s["title"].id, title)])

    def remove(name: str):
        return lambda tx: delete_item(tx, s["inv"].id, s[name].id, tx.items.get(s["inv"].id, s[name].id).revision)

    return [
        lambda tx: keep("inv", create_inventory(tx, {"name": "Numbers", "description": None, "group_id": None})),
        lambda tx: keep("title", create_field(tx, s["inv"].id, field("Title", "text"))),
        lambda tx: keep("plain", create_field(tx, s["inv"].id, field("Plain", "id"))),
        lambda tx: keep("reuse", create_field(tx, s["inv"].id, field("Reuse", "id", reuse_deleted_ids=True))),
        lambda tx: keep("r1", row("one")(tx)),
        lambda tx: keep("r2", row("two")(tx)),
        lambda tx: keep("r3", row("three")(tx)),
        lambda tx: keep("r4", row("four")(tx)),
        remove("r2"), remove("r4"),
        # Every numeric cell reserves its number (floats too); booleans and nulls do not.
        lambda tx: keep("flag", create_field(tx, s["inv"].id, field("Flag", "boolean"))),
        lambda tx: keep("size", create_field(tx, s["inv"].id, field("Size", "number"))),
        lambda tx: create_item(tx, s["inv"].id, [CellInput(s["flag"].id, True), CellInput(s["size"].id, 2.5)]),
        lambda tx: create_item(tx, s["inv"].id, [CellInput(s["flag"].id, False), CellInput(s["size"].id, 3)]),
        lambda tx: create_item(tx, s["inv"].id, [CellInput(s["size"].id, None)]),
        lambda tx: tx.items.assigned_numbers(s["flag"].id),
        lambda tx: tx.items.assigned_numbers(s["size"].id),
        lambda tx: keep("r5", row("five")(tx)),
        lambda tx: keep("r6", row("six")(tx)),
        lambda tx: keep("r7", row("seven")(tx)),
        lambda tx: tx.items.assigned_numbers(s["reuse"].id),
        lambda tx: tx.items.assigned_numbers(s["plain"].id),
        lambda tx: update_field(tx, s["inv"].id, s["reuse"].id, {"reuse_deleted_ids": False}),
        remove("r7"),
        lambda tx: keep("r8", row("eight")(tx)),
        lambda tx: update_field(tx, s["inv"].id, s["reuse"].id, {"reuse_deleted_ids": True}),
        lambda tx: keep("r9", row("nine")(tx)),
        lambda tx: keep("late", create_field(tx, s["inv"].id, field("Late", "id"))),
        lambda tx: tx.items.list(s["inv"].id),
        lambda tx: tx.fields.list(s["inv"].id),
        lambda tx: save_table(tx, s["inv"].id, {
            "expected_configuration_revision": tx.inventories.get(s["inv"].id).configuration_revision,
            "items": [],
            "new_items": [{"values": [CellInput(s["title"].id, "batch1")]}, {"values": [CellInput(s["title"].id, "batch2")]}],
        }),
        lambda tx: tx.fields.set_last_assigned_id(s["plain"].id, 2**53 - 2),
        lambda tx: row("near the end")(tx),
        lambda tx: row("past the end")(tx),
        lambda tx: delete_field(tx, s["inv"].id, s["reuse"].id),
        lambda tx: keep("again", create_field(tx, s["inv"].id, field("Again", "id"))),
        lambda tx: dump(tx),
    ]


def configuration_operations() -> list:
    """Templates and their instantiation, and the configuration editor with failing drafts."""
    s: dict = {}

    def keep(name, value):
        s[name] = value
        return value

    definition = [
        {"name": "Name", "field_type": "text", "max_length": 50, "is_required": True, "is_sortable": True, "reuse_deleted_ids": False, "options": []},
        {"name": "Kind", "field_type": "select", "max_length": None, "is_required": False, "is_sortable": True, "reuse_deleted_ids": False, "options": [{"name": "b"}, {"name": "Ä"}]},
        {"name": "No", "field_type": "id", "max_length": None, "is_required": False, "is_sortable": False, "reuse_deleted_ids": True, "options": []},
    ]

    def draft(**parts) -> dict:
        return {
            "expected_revision": s["inv"].configuration_revision if "revision" not in parts else parts.pop("revision"),
            "inventory": {}, "fields": [], "options": [], **parts,
        }

    return [
        lambda tx: keep("group", create_group(tx, {"name": "Stores"})),
        lambda tx: keep("template", create_template(tx, {"name": "Equipment", "description": "base", "fields": definition})),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "All", "description": None, "expected_revision": 1}),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "Some", "description": "d", "group_id": s["group"].id, "expected_revision": 1, "field_indexes": [2, 0]}),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "Stale", "description": None, "expected_revision": 5}),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "Range", "description": None, "expected_revision": 1, "field_indexes": [7]}),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "NoGroup", "description": None, "group_id": "00000000-0000-4000-8000-0000000fffff", "expected_revision": 1}),
        lambda tx: tx.inventories.list(),
        lambda tx: keep("inv", tx.inventories.list()[0]),
        lambda tx: keep("fields", tx.fields.list(s["inv"].id)),
        lambda tx: save_draft(tx, s["inv"].id, draft(
            inventory={"name": "Renamed"},
            fields=[
                {"action": "create", "client_id": "new", "data": field("Extra", "multiselect", "p", "q")},
                {"action": "update", "field_id": s["fields"][0].id, "data": {"name": "Label", "is_required": False}},
                {"action": "delete", "field_id": s["fields"][2].id},
            ],
            options=[
                {"action": "create", "field_id": s["fields"][1].id, "data": {"name": "c"}},
                {"action": "update", "field_id": s["fields"][1].id, "option_id": s["fields"][1].options[0].id, "data": {"name": "B"}},
                {"action": "delete", "field_id": s["fields"][1].id, "option_id": s["fields"][1].options[1].id},
            ],
            field_order=[{"client_id": "new"}, {"field_id": s["fields"][1].id}, {"field_id": s["fields"][0].id}],
        )),
        lambda tx: dump(tx),
        # A failing draft changes nothing, not even the claimed revision: the last change names no field.
        lambda tx: save_draft(tx, s["inv"].id, draft(
            revision=tx.inventories.get(s["inv"].id).configuration_revision,
            inventory={"name": "Never"},
            fields=[
                {"action": "update", "field_id": s["fields"][0].id, "data": {"name": "Also never"}},
                {"action": "delete", "field_id": "00000000-0000-4000-8000-0000000fffff"},
            ],
        )),
        lambda tx: dump(tx),
        lambda tx: save_draft(tx, s["inv"].id, draft(revision=1)),
        lambda tx: save_draft(tx, s["inv"].id, draft(
            revision=tx.inventories.get(s["inv"].id).configuration_revision,
            field_order=[{"field_id": s["fields"][0].id}],
        )),
        lambda tx: update_template(tx, s["template"].id, {"name": "Equipment 2", "expected_revision": 1}),
        lambda tx: instantiate_template(tx, s["template"].id, {"name": "Old", "description": None, "expected_revision": 1}),
        lambda tx: delete_inventory(tx, s["inv"].id),
        lambda tx: delete_group(tx, s["group"].id),
        lambda tx: dump(tx),
    ]


def assert_same(test: unittest.TestCase, actual: list, expected: list) -> None:
    test.assertEqual(len(actual), len(expected))
    for index, (server, local) in enumerate(zip(actual, expected, strict=True)):
        with test.subTest(step=index):
            test.assertEqual(without_trigger_time(server), without_trigger_time(local))


class PersistenceTests:
    """The tests of both dialects; mixed with a database class that supplies ``engine()``."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.engine_ = self.engine()
        prepare_database(self.engine_)
        self.account = add_account(self.engine_)
        store_originals(self.engine_, self.account)
        self.store = ServerStore(self.engine_, self.account, 1)

    def test_groups_inventories_and_templates_match_the_local_adapter(self) -> None:
        with TemporaryDirectory() as directory:
            expected = observe(local_store(Path(directory)), group_inventory_template_operations())
        actual = observe(self.store, group_inventory_template_operations())
        self.assertEqual(len(actual), len(expected))
        for index, (server, local) in enumerate(zip(actual, expected, strict=True)):
            with self.subTest(step=index):
                self.assertEqual(without_trigger_time(server), without_trigger_time(local))
        self.assertTrue(any(isinstance(entry, dict) and "error" in entry for entry in actual))

    def test_fields_and_options_match_the_local_adapter_including_configuration_revisions(self) -> None:
        with TemporaryDirectory() as directory:
            expected = observe(local_store(Path(directory)), field_option_operations())
        actual = observe(self.store, field_option_operations())
        self.assertEqual(len(actual), len(expected))
        for index, (server, local) in enumerate(zip(actual, expected, strict=True)):
            with self.subTest(step=index):
                self.assertEqual(without_trigger_time(server), without_trigger_time(local))
        self.assertTrue(any(isinstance(entry, dict) and "error" in entry for entry in actual))

    def test_rows_files_and_views_match_the_local_adapter(self) -> None:
        with TemporaryDirectory() as directory:
            expected = observe(local_store(Path(directory)), item_file_view_operations())
        actual = observe(self.store, item_file_view_operations())
        self.assertEqual(len(actual), len(expected))
        for index, (server, local) in enumerate(zip(actual, expected, strict=True)):
            with self.subTest(step=index):
                self.assertEqual(without_trigger_time(server), without_trigger_time(local))
        errors = [entry["error"] for entry in actual if isinstance(entry, dict) and set(entry) == {"error"}]
        self.assertIn("inventory_item_conflict", errors)
        self.assertGreaterEqual(len(errors), 4)

    def references(self) -> list[tuple[str, str]]:
        with self.engine_.connect() as connection:
            return sorted(tuple(row) for row in connection.execute(
                select(file_references.c.holder_kind, file_references.c.holder_id).where(file_references.c.account_id == self.account)
            ))

    def test_attachments_hold_their_stored_originals_until_their_row_is_deleted(self) -> None:
        with self.store.transaction(write=True) as tx:
            inventory = create_inventory(tx, {"name": "Stock", "description": None, "group_id": None})
            files = create_field(tx, inventory.id, field("File", "attachment"))
            first, second = (
                stage_attachment(tx, inventory.id, files.id, new_id(), "a.txt", "text/plain", 10, staged_hash(1)).id
                for _ in range(2)
            )
        self.assertEqual(self.references(), sorted([("attachment", first), ("attachment", second)]))
        for size, sha256, code in ((10, "ee" * 32, "file_not_found"), (11, staged_hash(1), "hash_mismatch")):
            with self.subTest(code=code):
                with self.assertRaises(FileError) as refused, self.store.transaction(write=True) as tx:
                    stage_attachment(tx, inventory.id, files.id, new_id(), "b.txt", "text/plain", size, sha256)
                self.assertEqual(refused.exception.code, code)
                with self.store.transaction() as tx:
                    self.assertEqual(len(tx.attachments.for_inventory(inventory.id)), 2)
        with self.store.transaction(write=True) as tx:
            discard_attachment(tx, inventory.id, files.id, first)
        self.assertEqual(self.references(), [("attachment", second)])
        with self.store.transaction(write=True) as tx:
            delete_field(tx, inventory.id, files.id)
        self.assertEqual(self.references(), [])

    def prepared_rows(self) -> dict:
        """An inventory with a number field, an automatic ID field and one row."""
        with deterministic(), self.store.transaction(write=True) as tx:
            inventory = create_inventory(tx, {"name": "Stock", "description": None, "group_id": None})
            qty = create_field(tx, inventory.id, field("Qty", "number"))
            number = create_field(tx, inventory.id, field("No", "id"))
            item = create_item(tx, inventory.id, [CellInput(qty.id, 1)])
        return {"inventory": inventory, "qty": qty, "number": number, "item": item}

    def test_an_invalid_partial_batch_changes_nothing_including_numbers_revisions_and_claims(self) -> None:
        rows = self.prepared_rows()
        inventory, qty, item = rows["inventory"], rows["qty"], rows["item"]
        with self.store.transaction() as tx:
            before = dump(tx)
            configuration = tx.inventories.get(inventory.id).configuration_revision
        batch = {
            "expected_configuration_revision": configuration,
            "items": [{"item_id": item.id, "expected_revision": item.revision, "values": [CellInput(qty.id, 5)]}],
            "new_items": [{"values": [CellInput(qty.id, 6)]}, {"values": [CellInput(qty.id, "not a number")]}],
        }
        with self.assertRaises(DomainError), self.store.transaction(write=True) as tx:
            save_table(tx, inventory.id, batch)
        with self.store.transaction() as tx:
            self.assertEqual(dump(tx), before)
            self.assertEqual(tx.fields.get(inventory.id, rows["number"].id).last_assigned_id, 1)
        batch["new_items"].pop()
        with self.store.transaction(write=True) as tx:
            saved = save_table(tx, inventory.id, batch)
        self.assertEqual([entry.revision for entry in saved], [item.revision + 1, 1])
        self.assertEqual(saved[1].values[-1].value, 2)

    def test_concurrent_row_writers_confirm_exactly_one_per_revision(self) -> None:
        rows = self.prepared_rows()
        inventory, qty, item = rows["inventory"], rows["qty"], rows["item"]
        writers = 6
        stores = [ServerStore(self.engine(), self.account, 1) for _ in range(writers)]
        barrier = Barrier(writers)

        def edit(index: int) -> str:
            barrier.wait()
            try:
                with stores[index].transaction(write=True) as tx:
                    update_item(tx, inventory.id, item.id, {"values": [CellInput(qty.id, index)], "expected_revision": item.revision})
            except DomainError as error:
                return error.code
            return "saved"

        with ThreadPoolExecutor(writers) as threads:
            outcomes = list(threads.map(edit, range(writers)))
        self.assertEqual(sorted(outcomes), ["inventory_item_conflict"] * (writers - 1) + ["saved"])
        with self.store.transaction() as tx:
            current = tx.items.get(inventory.id, item.id)
        self.assertEqual(current.revision, item.revision + 1)
        self.assertEqual([cell.value for cell in current.values if cell.field_id == qty.id], [outcomes.index("saved")])

    def test_concurrent_creations_get_distinct_automatic_numbers(self) -> None:
        rows = self.prepared_rows()
        inventory, qty = rows["inventory"], rows["qty"]
        writers = 6
        stores = [ServerStore(self.engine(), self.account, 1) for _ in range(writers)]
        barrier = Barrier(writers)

        def create(index: int) -> None:
            barrier.wait()
            with stores[index].transaction(write=True) as tx:
                create_item(tx, inventory.id, [CellInput(qty.id, index)])

        with ThreadPoolExecutor(writers) as threads:
            list(threads.map(create, range(writers)))
        with self.store.transaction() as tx:
            numbers = sorted(tx.items.assigned_numbers(rows["number"].id))
            self.assertEqual(tx.fields.get(inventory.id, rows["number"].id).last_assigned_id, writers + 1)
        self.assertEqual(numbers, list(range(1, writers + 2)))

    def test_automatic_numbers_match_the_local_adapter(self) -> None:
        with TemporaryDirectory() as directory:
            expected = observe(local_store(Path(directory)), numbering_operations())
        actual = observe(self.store, numbering_operations())
        assert_same(self, actual, expected)
        errors = [entry["error"] for entry in actual if isinstance(entry, dict) and set(entry) == {"error"}]
        self.assertIn("automatic_id_exhausted", errors)

    def test_templates_and_the_configuration_editor_match_the_local_adapter(self) -> None:
        with TemporaryDirectory() as directory:
            expected = observe(local_store(Path(directory)), configuration_operations())
        actual = observe(self.store, configuration_operations())
        assert_same(self, actual, expected)
        refusals = [entry for entry in actual if isinstance(entry, dict) and ({"error"} == set(entry) or "input_error" in entry)]
        self.assertGreaterEqual(len(refusals), 5)
        # The failing draft left the dumps before and after it identical.
        self.assertEqual(actual[11], actual[13])

    def test_historically_valid_data_is_accepted_and_read_like_local(self) -> None:
        with TemporaryDirectory() as directory:
            database = Path(directory) / "legacy.db"
            shutil.copyfile(FIXTURE_DATABASE, database)
            add_legacy_oddities(database)
            expected = observe(SqliteStore(database), [read_everything])
            copy_into_server(database, self.engine_, self.account)
        actual = observe(self.store, [read_everything])
        self.assertEqual(actual, expected)
        self.assertGreater(len(actual[0]["dump"]["inventory_item_values"]), 6)
        self.assertTrue(any(row[3] is not None for row in actual[0]["dump"]["inventory_fields"]))

    def test_the_inventory_time_of_a_metadata_change_is_the_time_of_the_operation(self) -> None:
        # Local's trigger stamps the database clock; the server uses the operation's time.
        actual = observe(self.store, group_inventory_template_operations())
        renamed = actual[13]
        self.assertEqual((renamed["name"], renamed["configuration_revision"]), ("Toolbox", 2))
        self.assertTrue(renamed["updated_at"] > renamed["created_at"])

    def test_a_missing_account_or_wrong_generation_is_refused_before_any_access(self) -> None:
        for write in (False, True):
            with self.subTest(write=write):
                with self.assertRaises(UnknownAccount), ServerStore(self.engine_, new_id(), 1).transaction(write=write):
                    self.fail("The transaction must not open.")
                with self.assertRaises(GenerationChanged), ServerStore(self.engine_, self.account, 2).transaction(write=write):
                    self.fail("The transaction must not open.")

    def test_an_error_rolls_back_domain_rows(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "abort"), self.store.transaction(write=True) as tx:
            create_group(tx, {"name": "kept?"})
            raise RuntimeError("abort")
        with self.store.transaction() as tx:
            self.assertEqual(tx.groups.list(), [])


def add_legacy_oddities(database: Path) -> None:
    """Add rows that older versions could have stored: unusual IDs and times, odd flags, huge limits, odd text."""
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(
            """
            INSERT INTO inventory_groups (id, created_at, updated_at, name) VALUES
              ('Legacy-Group', '2020-02-30T25:61:61Z', '', 'ünï "cödé" \\ \u2028 \U0001F600');
            INSERT INTO inventories (id, created_at, updated_at, name, description, group_id) VALUES
              ('legacy_inventory', '2020-01-01', '2020-01-01', ' spaced name ', NULL, 'Legacy-Group');
            INSERT INTO inventory_fields (id, created_at, updated_at, inventory_id, name, field_type, max_length, position,
              last_assigned_id) VALUES ('legacy_field', '2020-01-01', '2020-01-01', 'legacy_inventory', 'n', 'number',
              9007199254740991, -3, 9007199254740990);
            INSERT INTO inventory_items (id, created_at, updated_at, inventory_id, revision, position) VALUES
              ('legacy_item', '2020-01-01', '2020-01-01', 'legacy_inventory', 9007199254740990, -5);
            INSERT INTO inventory_item_values (id, created_at, updated_at, item_id, field_id, value) VALUES
              ('legacy_value', '2020-01-01', '2020-01-01', 'legacy_item', 'legacy_field', '1e21'),
              ('legacy_null', '2020-01-01', '2020-01-01', 'legacy_item', 'legacy_field', NULL);
            INSERT INTO inventory_templates (id, created_at, updated_at, name, fields) VALUES
              ('legacy_template', '2020', '2020', 'Ä', '[]');
            """
        )
        db.commit()


def without_trigger_time(entry):
    """Drop ``updated_at`` of inventories: Local stamps it with SQLite's clock, the server with the operation time."""
    if isinstance(entry, dict):
        cleaned = {key: without_trigger_time(value) for key, value in entry.items()}
        if "configuration_revision" in cleaned:
            cleaned.pop("updated_at", None)
        return cleaned
    if isinstance(entry, list):
        return [without_trigger_time(value) for value in entry]
    return entry


class SqlitePersistenceTests(PersistenceTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresPersistenceTests(PersistenceTests, PostgresDatabase, unittest.TestCase):
    def test_two_accounts_with_equal_ids_do_not_affect_each_other(self) -> None:
        other = add_account(self.engine_)
        other_store = ServerStore(self.engine_, other, 1)
        shared = new_id()
        for store, name in ((self.store, "first"), (other_store, "second")):
            with store.transaction(write=True) as tx:
                tx.groups.create(Group(shared, name, STAMP, STAMP))
                tx.inventories.create(Inventory(new_id(), f"{name} inventory", None, shared, 1, STAMP, STAMP))
                tx.templates.create(Template(shared, name, None, 1, (), STAMP, STAMP))
        with self.store.transaction(write=True) as tx:
            tx.groups.rename(shared, "first renamed", "2026-01-01T00:00:01.000Z")
            tx.groups.delete(shared, "2026-01-01T00:00:02.000Z")
            tx.templates.claim(shared, 1, 2**53 - 1, "2026-01-01T00:00:03.000Z")
        with other_store.transaction() as tx:
            self.assertEqual([group.name for group in tx.groups.list()], ["second"])
            self.assertEqual([inventory.group_id for inventory in tx.inventories.list()], [shared])
            self.assertEqual(tx.inventories.list()[0].configuration_revision, 1)
            self.assertEqual(tx.templates.get(shared).revision, 1)
        with self.store.transaction() as tx:
            self.assertEqual(tx.groups.list(), [])
            self.assertEqual(tx.inventories.list()[0].group_id, None)

    def account_with_originals(self) -> str:
        account = add_account(self.engine_)
        store_originals(self.engine_, account)
        return account

    def test_the_same_operations_in_two_accounts_give_equal_results_and_no_cross_effects(self) -> None:
        # Deterministic IDs make every external ID equal in both accounts of a pair.
        for operations in (
            group_inventory_template_operations, field_option_operations, numbering_operations,
            configuration_operations, item_file_view_operations,
        ):
            with self.subTest(operations.__name__):
                first_store, second_store = (ServerStore(self.engine_, self.account_with_originals(), 1) for _ in range(2))
                self.assertEqual(observe(first_store, operations()), observe(second_store, operations()))
        first_store, second_store = (ServerStore(self.engine_, add_account(self.engine_), 1) for _ in range(2))
        observe(first_store, group_inventory_template_operations())
        observe(second_store, group_inventory_template_operations())
        snapshot = observe(second_store, [read_everything])
        # Changing and deleting everything in one account leaves the other account as it was.
        observe(first_store, [lambda tx: [delete_inventory(tx, inventory.id) for inventory in tx.inventories.list()]])
        observe(first_store, [lambda tx: [delete_group(tx, group.id) for group in tx.groups.list()]])
        observe(first_store, [lambda tx: [
            tx.templates.update(template.id, {"deleted_at": "2026-02-01T00:00:00.000Z"}, "2026-02-01T00:00:00.000Z")
            for template in tx.templates.list()
        ]])
        self.assertEqual(observe(second_store, [read_everything]), snapshot)
        self.assertNotEqual(observe(first_store, [read_everything]), snapshot)

    def test_an_account_cannot_see_the_records_of_another(self) -> None:
        other = add_account(self.engine_)
        other_store = ServerStore(self.engine_, other, 1)
        visible = observe(self.store, group_inventory_template_operations())
        self.assertTrue(any(entry for entry in visible))
        nothing = observe(other_store, [read_everything])[0]
        self.assertEqual(
            [nothing["groups"], nothing["templates"], nothing["inventories"], nothing["per_inventory"], nothing["views"]],
            [[], [], [], {}, []],
        )
        self.assertTrue(all(rows == [] for rows in nothing["dump"].values()))
        # Known IDs of the first account are plain "not found" for the second.
        inventory = observe(self.store, [lambda tx: tx.inventories.list()[0]])[0]
        with other_store.transaction(write=True) as tx:
            self.assertIsNone(tx.inventories.get(inventory["id"]))
            tx.inventories.tombstone(inventory["id"], "2026-02-01T00:00:00.000Z")
            tx.inventories.update(inventory["id"], {"name": "hijacked"}, "2026-02-01T00:00:00.000Z")
            self.assertFalse(tx.inventories.claim_configuration(inventory["id"], inventory["configuration_revision"], 2**53, "x"))
        self.assertEqual(observe(self.store, [lambda tx: tx.inventories.get(inventory["id"])])[0], inventory)

    def test_a_read_transaction_is_read_only_on_postgresql(self) -> None:
        with self.assertRaises(Exception), self.store.transaction() as tx:
            tx.groups.create(Group(new_id(), "x", STAMP, STAMP))


if __name__ == "__main__":
    unittest.main()
