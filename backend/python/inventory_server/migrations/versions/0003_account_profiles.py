"""Account name and status, managed by the operator CLI.

The DDL is written out, not derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_profiles",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("name_key", sa.Text, nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("updated_at", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", name="pk_account_profiles"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_account_profiles_account"),
        sa.UniqueConstraint("name_key", name="uq_account_profiles_name_key"),
        sa.CheckConstraint("status IN ('active', 'locked')", name="ck_account_profiles_status"),
    )


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
