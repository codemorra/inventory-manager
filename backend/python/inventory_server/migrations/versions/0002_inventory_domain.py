"""Inventory domain tables of an account.

Same table and column names as the Local schema plus ``account_id`` in every key, so each relation is
a composite foreign key and cannot cross accounts. Text identifiers and timestamps are unconstrained
``TEXT``: historically valid data is never rejected. Local's implicit insertion order (``rowid``) of
cells and files becomes an explicit ``ordinal``, unique per account.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

ACCOUNT = "account_id"


def _base(*extra: sa.Column) -> list[sa.Column]:
    return [
        sa.Column(ACCOUNT, sa.String(36), nullable=False),
        sa.Column("id", sa.Text, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("updated_at", sa.Text, nullable=False),
        sa.Column("deleted_at", sa.Text),
        *extra,
    ]


def _keys(table: str) -> list[sa.schema.SchemaItem]:
    return [
        sa.PrimaryKeyConstraint(ACCOUNT, "id", name=f"pk_{table}"),
        sa.ForeignKeyConstraint([ACCOUNT], ["accounts.id"], name=f"fk_{table}_account"),
    ]


def _parent(table: str, column: str, parent: str, parent_column: str = "id") -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [ACCOUNT, column], [f"{parent}.{ACCOUNT}", f"{parent}.{parent_column}"], name=f"fk_{table}_{column}"
    )


def upgrade() -> None:
    op.create_table("inventory_groups", *_base(sa.Column("name", sa.Text, nullable=False)), *_keys("inventory_groups"))
    op.create_table(
        "inventories",
        *_base(
            sa.Column("name", sa.Text, nullable=False), sa.Column("description", sa.Text), sa.Column("group_id", sa.Text),
            sa.Column("configuration_revision", sa.BigInteger, nullable=False, server_default="1"),
        ),
        *_keys("inventories"), _parent("inventories", "group_id", "inventory_groups"),
        sa.CheckConstraint("configuration_revision >= 1", name="ck_inventories_revision"),
    )
    op.create_table(
        "inventory_fields",
        *_base(
            sa.Column("inventory_id", sa.Text, nullable=False), sa.Column("name", sa.Text, nullable=False),
            sa.Column("field_type", sa.Text, nullable=False), sa.Column("max_length", sa.BigInteger),
            sa.Column("position", sa.BigInteger, nullable=False),
            sa.Column("is_required", sa.Integer, nullable=False, server_default="0"),
            sa.Column("is_sortable", sa.Integer, nullable=False, server_default="1"),
            sa.Column("reuse_deleted_ids", sa.Integer, nullable=False, server_default="0"),
            sa.Column("last_assigned_id", sa.BigInteger, nullable=False, server_default="0"),
        ),
        *_keys("inventory_fields"), _parent("inventory_fields", "inventory_id", "inventories"),
        sa.CheckConstraint("is_required IN (0, 1) AND is_sortable IN (0, 1) AND reuse_deleted_ids IN (0, 1)", name="ck_inventory_fields_flags"),
    )
    op.create_table(
        "inventory_field_options",
        *_base(
            sa.Column("field_id", sa.Text, nullable=False), sa.Column("name", sa.Text, nullable=False),
            sa.Column("position", sa.BigInteger, nullable=False),
        ),
        *_keys("inventory_field_options"), _parent("inventory_field_options", "field_id", "inventory_fields"),
    )
    op.create_table(
        "inventory_items",
        *_base(
            sa.Column("inventory_id", sa.Text, nullable=False),
            sa.Column("revision", sa.BigInteger, nullable=False, server_default="1"),
            sa.Column("position", sa.BigInteger, nullable=False, server_default="0"),
        ),
        *_keys("inventory_items"), _parent("inventory_items", "inventory_id", "inventories"),
        sa.CheckConstraint("revision >= 1", name="ck_inventory_items_revision"),
    )
    op.create_table(
        "inventory_item_values",
        *_base(
            sa.Column("item_id", sa.Text, nullable=False), sa.Column("field_id", sa.Text, nullable=False),
            sa.Column("value", sa.Text), sa.Column("ordinal", sa.BigInteger, nullable=False),
        ),
        *_keys("inventory_item_values"), _parent("inventory_item_values", "item_id", "inventory_items"),
        _parent("inventory_item_values", "field_id", "inventory_fields"),
        sa.UniqueConstraint(ACCOUNT, "ordinal", name="uq_inventory_item_values_ordinal"),
    )
    op.create_table(
        "inventory_templates",
        *_base(
            sa.Column("revision", sa.BigInteger, nullable=False, server_default="1"),
            sa.Column("name", sa.Text, nullable=False), sa.Column("description", sa.Text),
            sa.Column("fields", sa.Text, nullable=False),
        ),
        *_keys("inventory_templates"),
        sa.CheckConstraint("revision >= 1", name="ck_inventory_templates_revision"),
    )
    op.create_table(
        "inventory_attachments",
        *_base(
            sa.Column("inventory_id", sa.Text, nullable=False), sa.Column("field_id", sa.Text, nullable=False),
            sa.Column("item_id", sa.Text), sa.Column("filename", sa.Text, nullable=False),
            sa.Column("media_type", sa.Text, nullable=False), sa.Column("byte_size", sa.BigInteger, nullable=False),
            sa.Column("sha256", sa.Text), sa.Column("storage_purged", sa.Integer, nullable=False, server_default="0"),
            sa.Column("ordinal", sa.BigInteger, nullable=False),
        ),
        *_keys("inventory_attachments"), _parent("inventory_attachments", "inventory_id", "inventories"),
        _parent("inventory_attachments", "field_id", "inventory_fields"),
        _parent("inventory_attachments", "item_id", "inventory_items"),
        sa.UniqueConstraint(ACCOUNT, "ordinal", name="uq_inventory_attachments_ordinal"),
        sa.CheckConstraint("storage_purged IN (0, 1)", name="ck_inventory_attachments_purged"),
    )
    op.create_table(
        "inventory_views",
        sa.Column(ACCOUNT, sa.String(36), nullable=False),
        sa.Column("inventory_id", sa.Text, nullable=False),
        sa.Column("revision", sa.BigInteger, nullable=False, server_default="1"),
        sa.Column("preferences", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint(ACCOUNT, "inventory_id", name="pk_inventory_views"),
        sa.ForeignKeyConstraint([ACCOUNT], ["accounts.id"], name="fk_inventory_views_account"),
        sa.ForeignKeyConstraint(
            [ACCOUNT, "inventory_id"], ["inventories.account_id", "inventories.id"], name="fk_inventory_views_inventory",
            ondelete="CASCADE",
        ),
    )
    for name, table, columns in (
        ("ix_inventories_active_name", "inventories", [ACCOUNT, "deleted_at", "name"]),
        ("ix_inventory_fields_active_position", "inventory_fields", [ACCOUNT, "inventory_id", "deleted_at", "position"]),
        ("ix_inventory_options_active_position", "inventory_field_options", [ACCOUNT, "field_id", "deleted_at", "position"]),
        ("ix_inventory_items_active_created", "inventory_items", [ACCOUNT, "inventory_id", "deleted_at", "created_at"]),
        ("ix_inventory_values_item_active", "inventory_item_values", [ACCOUNT, "item_id", "deleted_at"]),
        ("ix_inventory_values_field", "inventory_item_values", [ACCOUNT, "field_id"]),
        ("ix_inventory_attachments_item_active", "inventory_attachments", [ACCOUNT, "item_id", "deleted_at"]),
        ("ix_inventory_attachments_field_active", "inventory_attachments", [ACCOUNT, "field_id", "deleted_at"]),
        ("ix_inventory_attachments_cleanup", "inventory_attachments", [ACCOUNT, "deleted_at", "storage_purged"]),
        ("ix_inventory_templates_active_name", "inventory_templates", [ACCOUNT, "deleted_at", "name"]),
    ):
        op.create_index(name, table, columns)


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
