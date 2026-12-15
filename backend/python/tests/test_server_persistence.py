"""Verify the server adapter of the domain ports on SQLite and PostgreSQL, against the Local adapter."""

import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from inventory_domain.fields import create_field, update_field
from inventory_domain.groups import create_group, delete_group, rename_group
from inventory_domain.inventories import create_inventory, update_inventory
from inventory_domain.options import create_option, delete_option, rename_option
from inventory_domain.records import Group, Inventory, Option, Template
from inventory_domain.templates import create_template, delete_template, update_template
from inventory_server.database import prepare_database
from inventory_server.persistence import ServerStore
from inventory_server.store import GenerationChanged, UnknownAccount

from parity import local_store, observe, revisions
from server_dialects import PostgresDatabase, SqliteDatabase, add_account, new_id, requires_postgresql

STAMP = "2026-01-01T00:00:00.000Z"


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


class PersistenceTests:
    """The tests of both dialects; mixed with a database class that supplies ``engine()``."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.engine_ = self.engine()
        prepare_database(self.engine_)
        self.account = add_account(self.engine_)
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

    def test_a_read_transaction_is_read_only_on_postgresql(self) -> None:
        with self.assertRaises(Exception), self.store.transaction() as tx:
            tx.groups.create(Group(new_id(), "x", STAMP, STAMP))


if __name__ == "__main__":
    unittest.main()
