"""Scheduled server backups: one settings row with the state of the last run.

Additive: without a row the schedule is disabled with its defaults. The DDL is written out, not
derived from ``schema.metadata``; a test compares both.
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "backup_schedule",
        sa.Column("singleton", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Integer, nullable=False),
        sa.Column("frequency", sa.String(6), nullable=False),
        sa.Column("hours", sa.Integer),
        sa.Column("time_of_day", sa.String(5), nullable=False),
        sa.Column("weekday", sa.Integer),
        sa.Column("directory", sa.Text),
        sa.Column("max_count", sa.Integer),
        sa.Column("max_age_days", sa.Integer),
        sa.Column("updated_at", sa.String(24), nullable=False),
        sa.Column("last_run_at", sa.String(24)),
        sa.Column("last_result", sa.String(7)),
        sa.Column("last_error", sa.Text),
        sa.Column("last_success_at", sa.String(24)),
        sa.Column("last_backup", sa.Text),
        sa.PrimaryKeyConstraint("singleton", name="pk_backup_schedule"),
        sa.CheckConstraint("singleton = 1", name="ck_backup_schedule_singleton"),
        sa.CheckConstraint("enabled IN (0, 1)", name="ck_backup_schedule_enabled"),
        sa.CheckConstraint("frequency IN ('daily', 'weekly', 'hours')", name="ck_backup_schedule_frequency"),
        sa.CheckConstraint("hours IS NULL OR (hours >= 1 AND hours <= 168)", name="ck_backup_schedule_hours"),
        sa.CheckConstraint("weekday IS NULL OR (weekday >= 0 AND weekday <= 6)", name="ck_backup_schedule_weekday"),
        sa.CheckConstraint("max_count IS NULL OR max_count >= 1", name="ck_backup_schedule_count"),
        sa.CheckConstraint("max_age_days IS NULL OR max_age_days >= 1", name="ck_backup_schedule_age"),
        sa.CheckConstraint("last_result IS NULL OR last_result IN ('success', 'failure')", name="ck_backup_schedule_result"),
    )


def downgrade() -> None:
    raise NotImplementedError("The server schema is never downgraded.")
