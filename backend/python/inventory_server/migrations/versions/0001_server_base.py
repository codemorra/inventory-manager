"""Server base: identity, accounts, account data, object identities and feed.

The DDL is written out here and not derived from ``schema.metadata``, so a later change of the
metadata cannot alter what this revision creates; a test compares both.
"""

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

KINDS = "'group', 'inventory', 'field', 'option', 'template', 'item', 'attachment'"


def upgrade() -> None:
    op.create_table(
        "server_identity",
        sa.Column("singleton", sa.Integer, nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("schema_family", sa.Integer, nullable=False),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("singleton", name="pk_server_identity"),
        sa.UniqueConstraint("id", name="uq_server_identity_id"),
        sa.CheckConstraint("singleton = 1", name="ck_server_identity_singleton"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_server_identity_uuid"),
        sa.CheckConstraint("schema_family >= 1", name="ck_server_identity_family"),
    )
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_accounts"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_accounts_uuid"),
    )
    op.create_table(
        "account_data",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("data_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("feed_head", sa.Integer, nullable=False),
        sa.Column("retained_after", sa.Integer, nullable=False),
        sa.PrimaryKeyConstraint("account_id", name="pk_account_data"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_account_data_account"),
        sa.UniqueConstraint("data_id", name="uq_account_data_data_id"),
        sa.CheckConstraint("length(data_id) = 36 AND data_id = lower(data_id)", name="ck_account_data_uuid"),
        sa.CheckConstraint("generation >= 1", name="ck_account_data_generation"),
        sa.CheckConstraint("feed_head >= 0", name="ck_account_data_head"),
        sa.CheckConstraint("retained_after >= 0 AND retained_after <= feed_head", name="ck_account_data_retained"),
    )
    op.create_table(
        "objects",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("deleted", sa.Integer, nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("account_id", "kind", "id", name="pk_objects"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_objects_account"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_objects_uuid"),
        sa.CheckConstraint(f"kind IN ({KINDS})", name="ck_objects_kind"),
        sa.CheckConstraint("revision >= 1", name="ck_objects_revision"),
        sa.CheckConstraint("deleted IN (0, 1)", name="ck_objects_deleted"),
    )
    op.create_table(
        "feed_entries",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("object_id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.PrimaryKeyConstraint("account_id", "generation", "position", name="pk_feed_entries"),
        sa.ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_feed_entries_account_data"),
        sa.ForeignKeyConstraint(
            ["account_id", "kind", "object_id"], ["objects.account_id", "objects.kind", "objects.id"],
            name="fk_feed_entries_object",
        ),
        sa.CheckConstraint("generation >= 1", name="ck_feed_entries_generation"),
        sa.CheckConstraint("position >= 1", name="ck_feed_entries_position"),
        sa.CheckConstraint("revision >= 1", name="ck_feed_entries_revision"),
    )
    if op.get_bind().dialect.name == "sqlite":
        # SQLite serves exactly one inventory account; the constant key makes every second row a duplicate.
        op.execute("CREATE UNIQUE INDEX uq_accounts_single_account ON accounts ((1))")
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    op.execute(
        sa.text("INSERT INTO server_identity (singleton, id, schema_family, created_at) VALUES (1, :id, 1, :now)")
        .bindparams(id=str(uuid.uuid4()), now=now)
    )


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
