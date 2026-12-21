"""Base point of the Local chain: the Drizzle head (``backend/drizzle/0009``), unchanged.

The Drizzle SQL chain and its ledger stay as 1.1.0 wrote them; the migration flow applies it first and
checks the exact head schema before this revision runs. Every Local revision is plain SQL with fixed
text, so the stored schema never depends on the installed Alembic or SQLAlchemy version.
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

DRIZZLE_HEAD = 10


def upgrade() -> None:
    applied = op.get_bind().execute(sa.text("SELECT count(*) FROM __drizzle_migrations")).scalar_one()
    if applied != DRIZZLE_HEAD:
        raise RuntimeError("The Local chain starts only on the Drizzle head.")


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")
