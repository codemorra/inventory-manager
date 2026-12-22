"""Replacements of account data by a device: the record, its staged pages and documents.

Additive: the tables start empty, and databases and archives of revision 0009 stay valid. The DDL is
written out, not derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "replacements",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("data_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("head", sa.Integer, nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(19)),
        sa.Column("new_generation", sa.Integer),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.Column("updated_at", sa.String(24), nullable=False),
        sa.Column("expires_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "id", name="pk_replacements"),
        sa.ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_replacements_account_data"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_replacements_device"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_replacements_uuid"),
        sa.CheckConstraint("generation >= 1 AND head >= 0", name="ck_replacements_binding"),
        sa.CheckConstraint("state IN ('staging', 'backing-up', 'activated', 'failed')", name="ck_replacements_state"),
        sa.CheckConstraint(
            "(state = 'failed') = (reason IS NOT NULL) AND (state = 'activated') = (new_generation IS NOT NULL)",
            name="ck_replacements_outcome",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR reason IN ('backup-failed', 'precondition-failed', 'interrupted')",
            name="ck_replacements_reason",
        ),
    )
    op.create_index("ix_replacements_device", "replacements", ["account_id", "device_id"])
    op.create_index("ix_replacements_expiry", "replacements", ["expires_at"])
    op.create_table(
        "replacement_pages",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("replacement_id", sa.String(36), nullable=False),
        sa.Column("page", sa.Integer, nullable=False),
        sa.Column("objects", sa.Integer, nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "replacement_id", "page", name="pk_replacement_pages"),
        sa.ForeignKeyConstraint(
            ["account_id", "replacement_id"], ["replacements.account_id", "replacements.id"],
            name="fk_replacement_pages_replacement",
        ),
        sa.CheckConstraint("page >= 1 AND objects >= 0", name="ck_replacement_pages_page"),
        sa.CheckConstraint("length(content_hash) = 64", name="ck_replacement_pages_hash"),
    )
    op.create_table(
        "replacement_documents",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("replacement_id", sa.String(36), nullable=False),
        sa.Column("object_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("page", sa.Integer, nullable=False),
        sa.Column("document", sa.Text, nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "replacement_id", "object_id", name="pk_replacement_documents"),
        sa.ForeignKeyConstraint(
            ["account_id", "replacement_id", "page"],
            ["replacement_pages.account_id", "replacement_pages.replacement_id", "replacement_pages.page"],
            name="fk_replacement_documents_page",
        ),
        sa.CheckConstraint(
            "length(object_id) = 36 AND object_id = lower(object_id)", name="ck_replacement_documents_uuid",
        ),
        sa.CheckConstraint("length(content_hash) = 64", name="ck_replacement_documents_hash"),
    )


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
