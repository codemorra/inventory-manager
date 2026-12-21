"""Suspended devices: a full restore without a usable current database restores devices suspended.

A suspended device does not authenticate until the operator resumes it. Additive: existing devices
stay unsuspended. The DDL is written out, not derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("suspended_at", sa.String(24)))


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
