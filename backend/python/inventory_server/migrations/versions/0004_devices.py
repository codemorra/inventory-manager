"""Paired devices and their single-use pairing codes.

Device secrets and pairing codes are stored only as SHA-256 check values. A revoked device keeps its
row (ID, name, times) for diagnostics but no longer authenticates. The DDL is written out, not
derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "devices",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("secret_hash", sa.String(64), nullable=False),
        sa.Column("pending_secret_hash", sa.String(64)),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.Column("last_seen_at", sa.String(24)),
        sa.Column("revoked_at", sa.String(24)),
        sa.PrimaryKeyConstraint("id", name="pk_devices"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_devices_account"),
        sa.CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_devices_uuid"),
        sa.CheckConstraint(
            "length(secret_hash) = 64 AND (pending_secret_hash IS NULL OR length(pending_secret_hash) = 64)",
            name="ck_devices_secret_hash",
        ),
    )
    op.create_index("ix_devices_account", "devices", ["account_id"])
    op.create_table(
        "pairing_codes",
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.String(24), nullable=False),
        sa.Column("expires_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("code_hash", name="pk_pairing_codes"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_pairing_codes_account"),
        sa.CheckConstraint("length(code_hash) = 64", name="ck_pairing_codes_hash"),
    )
    op.create_index("ix_pairing_codes_account", "pairing_codes", ["account_id"])


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
