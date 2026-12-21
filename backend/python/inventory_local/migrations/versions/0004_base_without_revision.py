"""The confirmed base keeps no server revision.

Feed pages and snapshots carry object documents without their server revision (contract 1 sections
11.2 and 11.3), so the base cannot record one. ``sync_base`` is rebuilt without the column; its rows,
if any, are kept.
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

KINDS = "'group', 'inventory', 'field', 'option', 'template', 'item', 'attachment'"

STATEMENTS = (
    f"""CREATE TABLE sync_base_next (
	kind text NOT NULL CHECK (kind IN ({KINDS})),
	object_id text NOT NULL,
	document text NOT NULL,
	content_hash text NOT NULL CHECK (length(content_hash) = 64),
	deleted integer DEFAULT 0 NOT NULL CHECK (deleted IN (0, 1)),
	PRIMARY KEY (kind, object_id)
)""",
    """INSERT INTO sync_base_next (kind, object_id, document, content_hash, deleted)
SELECT kind, object_id, document, content_hash, deleted FROM sync_base""",
    "DROP TABLE sync_base",
    "ALTER TABLE sync_base_next RENAME TO sync_base",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")
