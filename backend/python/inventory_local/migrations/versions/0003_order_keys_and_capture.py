"""Business order keys and local change capture.

Items, fields and options get an ``order_key`` (contract 1 section 5.8), assigned from the current order
of every container (items: position, newest first, ID; fields and options: position, ID), deleted rows
included. Afterwards the keys follow the integer positions the 1.1.0 API writes: a write that inserts
a row or changes a position records its container in ``sync_order_dirty``, and the adapter re-keys
those containers before the commit, changing only the keys of created or moved rows.

Triggers mark every changed synchronized object in ``sync_marks`` in the same transaction, with the
next value of ``sync_clock``; while ``sync_apply_guard`` holds a row (only inside the transaction of a
remote apply) nothing is marked. The statements are generated here from fixed text, so the stored
schema is the same whatever version of Alembic or SQLAlchemy runs them.
"""

from alembic import op

from inventory_domain.sync.order import keys_between

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

GUARD = "NOT EXISTS (SELECT 1 FROM sync_apply_guard)"
# Table, kind, content columns of synchronized objects; changes of other columns (revisions, times,
# positions, purge flags) are no content.
CAPTURED = (
    ("inventory_groups", "group", ("name", "deleted_at")),
    ("inventories", "inventory", ("name", "description", "group_id", "deleted_at")),
    ("inventory_fields", "field", (
        "inventory_id", "name", "field_type", "max_length", "is_required", "is_sortable", "reuse_deleted_ids",
        "last_assigned_id", "order_key", "deleted_at",
    )),
    ("inventory_field_options", "option", ("field_id", "name", "order_key", "deleted_at")),
    ("inventory_templates", "template", ("name", "description", "fields", "deleted_at")),
    ("inventory_items", "item", ("inventory_id", "order_key", "deleted_at")),
    ("inventory_attachments", "attachment", (
        "inventory_id", "field_id", "item_id", "filename", "media_type", "byte_size", "sha256", "deleted_at",
    )),
)
CELL_COLUMNS = ("item_id", "field_id", "value", "deleted_at")
# Ordered tables and the column naming their container.
ORDERED = (
    ("inventory_items", "item", "inventory_id", "position, created_at DESC, id"),
    ("inventory_fields", "field", "inventory_id", "position, id"),
    ("inventory_field_options", "option", "field_id", "position, id"),
)


def _mark(kind: str, identity: str) -> str:
    return (
        "\tUPDATE sync_clock SET value = value + 1;\n"
        f"\tINSERT INTO sync_marks (kind, object_id, counter) VALUES ('{kind}', {identity}, "
        "(SELECT value FROM sync_clock))\n"
        "\t\tON CONFLICT (kind, object_id) DO UPDATE SET counter = excluded.counter;\n"
    )


def _trigger(name: str, event: str, table: str, condition: str, body: str) -> str:
    return f"CREATE TRIGGER {name} AFTER {event} ON {table}\nWHEN {condition}\nBEGIN\n{body}END"


def _capture() -> list[str]:
    statements = []
    for table, kind, columns in CAPTURED:
        bound = {"INSERT": "", "UPDATE": "", "DELETE": ""}
        if kind == "attachment":
            # Staged uploads are local until they are bound to an item.
            bound = {
                "INSERT": " AND NEW.item_id IS NOT NULL",
                "UPDATE": " AND (NEW.item_id IS NOT NULL OR OLD.item_id IS NOT NULL)",
                "DELETE": " AND OLD.item_id IS NOT NULL",
            }
        statements += [
            _trigger(f"sync_mark_{kind}_insert", "INSERT", table, GUARD + bound["INSERT"], _mark(kind, "NEW.id")),
            _trigger(
                f"sync_mark_{kind}_update", f"UPDATE OF {', '.join(columns)}", table, GUARD + bound["UPDATE"],
                _mark(kind, "NEW.id"),
            ),
            _trigger(f"sync_mark_{kind}_delete", "DELETE", table, GUARD + bound["DELETE"], _mark(kind, "OLD.id")),
        ]
    statements += [
        _trigger("sync_mark_cell_insert", "INSERT", "inventory_item_values", GUARD, _mark("item", "NEW.item_id")),
        _trigger(
            "sync_mark_cell_update", f"UPDATE OF {', '.join(CELL_COLUMNS)}", "inventory_item_values", GUARD,
            _mark("item", "NEW.item_id") + _mark("item", "OLD.item_id"),
        ),
        _trigger("sync_mark_cell_delete", "DELETE", "inventory_item_values", GUARD, _mark("item", "OLD.item_id")),
    ]
    return statements


def _ordering() -> list[str]:
    statements = []
    for table, kind, container, _order in ORDERED:
        record = f"\tINSERT OR IGNORE INTO sync_order_dirty (kind, container_id) VALUES ('{kind}', NEW.{container});\n"
        statements += [
            _trigger(f"sync_order_{kind}_insert", "INSERT", table, "1", record),
            _trigger(
                f"sync_order_{kind}_position", "UPDATE OF position", table, "OLD.position IS NOT NEW.position", record,
            ),
        ]
    return statements


STATEMENTS = (
    "ALTER TABLE inventory_items ADD order_key text",
    "ALTER TABLE inventory_fields ADD order_key text",
    "ALTER TABLE inventory_field_options ADD order_key text",
    # Containers whose positions changed in the open transaction; empty after every commit.
    """CREATE TABLE sync_order_dirty (
	kind text NOT NULL CHECK (kind IN ('item', 'field', 'option')),
	container_id text NOT NULL,
	PRIMARY KEY (kind, container_id)
)""",
    # Holds a row only inside the transaction of a remote apply.
    """CREATE TABLE sync_apply_guard (
	singleton integer PRIMARY KEY NOT NULL CHECK (singleton = 1)
)""",
)


def upgrade() -> None:
    connection = op.get_bind()
    for statement in STATEMENTS:
        op.execute(statement)
    for table, _kind, container, order in ORDERED:
        rows = connection.exec_driver_sql(f"SELECT {container}, id FROM {table} ORDER BY {container}, {order}").all()
        groups: dict[str, list[str]] = {}
        for container_id, row_id in rows:
            groups.setdefault(container_id, []).append(row_id)
        updates = [
            (key, row_id)
            for ids in groups.values()
            for key, row_id in zip(keys_between(None, None, len(ids)), ids, strict=True)
        ]
        if updates:
            connection.exec_driver_sql(f"UPDATE {table} SET order_key = ? WHERE id = ?", updates)
    for statement in [*_capture(), *_ordering()]:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")
