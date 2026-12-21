"""Order keys that follow the integer positions of the 1.1.0 API.

Writes keep setting positions; triggers record the containers of inserted or moved rows in
``sync_order_dirty``. Before every commit :func:`settle_order` gives those containers' active rows keys
in their position order (items: position, newest first, ID; fields and options: position, ID),
keeping the keys of a longest increasing run, so only created or moved rows get new keys. Key order
and position order of active rows are therefore the same after every commit.
"""

from sqlalchemy.engine import Connection

from inventory_domain.sync.order import rekey

ORDERED = {
    "item": ("inventory_items", "inventory_id", "position, created_at DESC, id"),
    "field": ("inventory_fields", "inventory_id", "position, id"),
    "option": ("inventory_field_options", "field_id", "position, id"),
}


def settle_order(connection: Connection) -> None:
    """Re-key the containers recorded in ``sync_order_dirty``; run inside the write transaction."""
    dirty = connection.exec_driver_sql("SELECT kind, container_id FROM sync_order_dirty").all()
    for kind, container_id in dirty:
        table, container, order = ORDERED[kind]
        rows = connection.exec_driver_sql(
            f"SELECT id, order_key FROM {table} WHERE {container} = ? AND deleted_at IS NULL ORDER BY {order}",
            (container_id,),
        ).all()
        keys = rekey([key for _id, key in rows])
        changed = [(key, row_id) for (row_id, current), key in zip(rows, keys, strict=True) if key != current]
        if changed:
            connection.exec_driver_sql(f"UPDATE {table} SET order_key = ? WHERE id = ?", changed)
    if dirty:
        connection.exec_driver_sql("DELETE FROM sync_order_dirty")
