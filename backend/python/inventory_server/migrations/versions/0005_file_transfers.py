"""Originals of the accounts: file instances, resumable uploads and the references that hold instances.

The DDL is written out, not derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

PUBLISHED = sa.text("state = 'published'")


def upgrade() -> None:
    op.create_table(
        "file_instances",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.BigInteger, nullable=False),
        sa.Column("state", sa.String(9), nullable=False),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "id", name="pk_file_instances"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_file_instances_account"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_file_instances_uuid"),
        sa.CheckConstraint("length(sha256) = 64 AND sha256 = lower(sha256)", name="ck_file_instances_sha256"),
        sa.CheckConstraint("byte_size >= 0", name="ck_file_instances_size"),
        sa.CheckConstraint("state IN ('pending', 'published', 'releasing')", name="ck_file_instances_state"),
    )
    op.create_index(
        "uq_file_instances_published", "file_instances", ["account_id", "sha256"], unique=True,
        sqlite_where=PUBLISHED, postgresql_where=PUBLISHED,
    )
    op.create_index("ix_file_instances_state", "file_instances", ["account_id", "state"])
    op.create_table(
        "file_uploads",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.BigInteger, nullable=False),
        sa.Column("received", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.Column("expires_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "id", name="pk_file_uploads"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_file_uploads_account"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_file_uploads_device"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_file_uploads_uuid"),
        sa.CheckConstraint("length(sha256) = 64 AND sha256 = lower(sha256)", name="ck_file_uploads_sha256"),
        sa.CheckConstraint("received >= 0 AND received <= byte_size", name="ck_file_uploads_received"),
    )
    op.create_index("ix_file_uploads_device", "file_uploads", ["account_id", "device_id"])
    op.create_index("ix_file_uploads_expiry", "file_uploads", ["expires_at"])
    op.create_table(
        "file_references",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("instance_id", sa.String(36), nullable=False),
        sa.Column("holder_kind", sa.String(10), nullable=False),
        sa.Column("holder_id", sa.String(36), nullable=False),
        sa.Column("expires_at", sa.String(24)),
        sa.PrimaryKeyConstraint("account_id", "instance_id", "holder_kind", "holder_id", name="pk_file_references"),
        sa.ForeignKeyConstraint(
            ["account_id", "instance_id"], ["file_instances.account_id", "file_instances.id"],
            name="fk_file_references_instance",
        ),
        sa.CheckConstraint(
            "holder_kind IN ('attachment', 'upload', 'case', 'backup')", name="ck_file_references_kind",
        ),
    )
    op.create_index("ix_file_references_holder", "file_references", ["account_id", "holder_kind", "holder_id"])
    op.create_index("ix_file_references_expiry", "file_references", ["expires_at"])


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
