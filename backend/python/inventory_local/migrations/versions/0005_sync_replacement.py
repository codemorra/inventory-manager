"""A replacement of the server's account data that this device started (sync "take local").

At most one row: the replacement ID, the server and account data it replaces, the feed head it was
compared against and the change clock when the local state was read (the horizon). It survives
restarts, so the device recognizes the outcome after a lost answer, and while it exists no batch is
sent. Additive; existing rows are not touched.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

STATEMENTS = (
    """CREATE TABLE sync_replacement (
	singleton integer PRIMARY KEY NOT NULL CHECK (singleton = 1),
	id text NOT NULL,
	origin text NOT NULL,
	device_id text NOT NULL,
	account_data_id text NOT NULL,
	generation integer NOT NULL CHECK (generation >= 1),
	head integer NOT NULL CHECK (head >= 0),
	horizon integer NOT NULL CHECK (horizon >= 0),
	phase text NOT NULL CHECK (phase IN ('staging', 'activating')),
	started_at text NOT NULL
)""",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")
