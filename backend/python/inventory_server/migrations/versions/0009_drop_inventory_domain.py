"""Drop the inventory domain tables of revision 0002.

No server version writes them: sync keeps the confirmed state in ``objects``. The revision requires
every one of them to be empty and stops otherwise, before any change.
"""

import sqlalchemy as sa
from alembic import op

from inventory_server.database import IncompatibleDatabase

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

# Children before parents, the order they can be dropped in.
TABLES = (
    "inventory_views", "inventory_attachments", "inventory_item_values", "inventory_items", "inventory_field_options",
    "inventory_fields", "inventories", "inventory_groups", "inventory_templates",
)


def upgrade() -> None:
    connection = op.get_bind()
    for table in TABLES:
        if connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one():
            raise IncompatibleDatabase(
                f"The table {table} is not empty, which no released server version writes; the database cannot be upgraded."
            )
    for table in TABLES:
        op.drop_table(table)


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
