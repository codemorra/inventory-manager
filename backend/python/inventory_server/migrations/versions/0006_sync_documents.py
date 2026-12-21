"""Confirmed documents and device sync state: documents in ``objects``, before/after in the feed, kind ``case``.

``objects`` and ``feed_entries`` are rebuilt for the new columns and kind constraint. No earlier version
wrote either table, so the revision requires both to be empty and stops otherwise, before any change.
The DDL is written out, not derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

from inventory_server.database import IncompatibleDatabase

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

KINDS = "'group', 'inventory', 'field', 'option', 'template', 'item', 'attachment', 'case'"


def upgrade() -> None:
    connection = op.get_bind()
    for table in ("feed_entries", "objects"):
        if connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one():
            raise IncompatibleDatabase(
                f"The table {table} is not empty, which no released server version writes; the database cannot be upgraded."
            )
    op.drop_table("feed_entries")
    op.drop_table("objects")
    op.create_table(
        "objects",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("deleted", sa.Integer, nullable=False, server_default="0"),
        sa.Column("document", sa.Text, nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "kind", "id", name="pk_objects"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_objects_account"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_objects_uuid"),
        sa.CheckConstraint(f"kind IN ({KINDS})", name="ck_objects_kind"),
        sa.CheckConstraint("revision >= 1", name="ck_objects_revision"),
        sa.CheckConstraint("deleted IN (0, 1)", name="ck_objects_deleted"),
        sa.CheckConstraint("length(content_hash) = 64", name="ck_objects_hash"),
    )
    op.create_table(
        "feed_entries",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("object_id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("commit_start", sa.Integer, nullable=False),
        sa.Column("before_document", sa.Text),
        sa.Column("after_document", sa.Text, nullable=False),
        sa.Column("committed_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "generation", "position", name="pk_feed_entries"),
        sa.ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_feed_entries_account_data"),
        sa.ForeignKeyConstraint(
            ["account_id", "kind", "object_id"], ["objects.account_id", "objects.kind", "objects.id"],
            name="fk_feed_entries_object",
        ),
        sa.CheckConstraint("generation >= 1", name="ck_feed_entries_generation"),
        sa.CheckConstraint("position >= 1", name="ck_feed_entries_position"),
        sa.CheckConstraint("revision >= 1", name="ck_feed_entries_revision"),
        sa.CheckConstraint("commit_start >= 1 AND commit_start <= position", name="ck_feed_entries_commit"),
    )
    op.create_index(
        "ix_feed_entries_object", "feed_entries", ["account_id", "generation", "kind", "object_id", "position"],
    )
    op.create_table(
        "sync_devices",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("last_sequence", sa.BigInteger, nullable=False),
        sa.Column("lower_bound", sa.BigInteger, nullable=False),
        sa.Column("confirmed_position", sa.Integer, nullable=False),
        sa.Column("confirmed_at", sa.String(24)),
        sa.PrimaryKeyConstraint("account_id", "device_id", "generation", name="pk_sync_devices"),
        sa.ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_sync_devices_account_data"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_sync_devices_device"),
        sa.CheckConstraint("generation >= 1", name="ck_sync_devices_generation"),
        sa.CheckConstraint("lower_bound >= 0 AND lower_bound <= last_sequence", name="ck_sync_devices_sequence"),
        sa.CheckConstraint("confirmed_position >= 0", name="ck_sync_devices_position"),
    )
    op.create_table(
        "sync_receipts",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("sequence", sa.BigInteger, nullable=False),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("response", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("account_id", "device_id", "generation", "sequence", name="pk_sync_receipts"),
        sa.ForeignKeyConstraint(
            ["account_id", "device_id", "generation"],
            ["sync_devices.account_id", "sync_devices.device_id", "sync_devices.generation"],
            name="fk_sync_receipts_device",
        ),
        sa.CheckConstraint("sequence >= 1", name="ck_sync_receipts_sequence"),
        sa.CheckConstraint("length(payload_sha256) = 64", name="ck_sync_receipts_hash"),
    )


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
