"""Sync client state: binding, confirmed base, change marks, outgoing operations, cases, protected
originals and integrity reports. Additive; every table starts empty except the change clock."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

KINDS = "'group', 'inventory', 'field', 'option', 'template', 'item', 'attachment'"

STATEMENTS = (
    # The binding to one account data generation of one server; no row means unbound.
    """CREATE TABLE sync_binding (
	singleton integer PRIMARY KEY NOT NULL CHECK (singleton = 1),
	origin text NOT NULL,
	account_data_id text NOT NULL,
	generation integer NOT NULL CHECK (generation >= 1),
	device_id text NOT NULL,
	bound_at text NOT NULL,
	state text NOT NULL CHECK (state IN ('active', 'paused', 'locked')),
	reason text,
	missing text,
	cursor text,
	position integer DEFAULT 0 NOT NULL CHECK (position >= 0),
	last_sequence integer DEFAULT 0 NOT NULL CHECK (last_sequence >= 0)
)""",
    # Source of the change counters of marks; it only grows, also while unbound.
    """CREATE TABLE sync_clock (
	singleton integer PRIMARY KEY NOT NULL CHECK (singleton = 1),
	value integer NOT NULL CHECK (value >= 0)
)""",
    "INSERT INTO sync_clock (singleton, value) VALUES (1, 0)",
    # The last confirmed document of every object the binding knows.
    f"""CREATE TABLE sync_base (
	kind text NOT NULL CHECK (kind IN ({KINDS})),
	object_id text NOT NULL,
	document text NOT NULL,
	content_hash text NOT NULL CHECK (length(content_hash) = 64),
	revision integer NOT NULL CHECK (revision >= 1),
	deleted integer DEFAULT 0 NOT NULL CHECK (deleted IN (0, 1)),
	PRIMARY KEY (kind, object_id)
)""",
    # A local change not yet confirmed; ``edit_base`` is the document the change was made on when
    # remote apply advanced the base meanwhile.
    f"""CREATE TABLE sync_marks (
	kind text NOT NULL CHECK (kind IN ({KINDS})),
	object_id text NOT NULL,
	counter integer NOT NULL CHECK (counter >= 1),
	edit_base text,
	PRIMARY KEY (kind, object_id)
)""",
    # Outgoing operations, persisted before the first send; the answer is stored with them.
    """CREATE TABLE sync_operations (
	sequence integer PRIMARY KEY NOT NULL CHECK (sequence >= 1),
	payload text NOT NULL,
	payload_sha256 text NOT NULL CHECK (length(payload_sha256) = 64),
	state text NOT NULL CHECK (state IN ('pending', 'answered')),
	answer text,
	created_at text NOT NULL,
	answered_at text
)""",
    # The marks an operation carries, with the counter they had when it was built.
    f"""CREATE TABLE sync_operation_objects (
	sequence integer NOT NULL REFERENCES sync_operations(sequence) ON DELETE CASCADE,
	kind text NOT NULL CHECK (kind IN ({KINDS})),
	object_id text NOT NULL,
	counter integer NOT NULL,
	PRIMARY KEY (sequence, kind, object_id)
)""",
    # Cases received from the server; they stay as local conflict records after unbinding.
    """CREATE TABLE sync_cases (
	id text PRIMARY KEY NOT NULL,
	account_data_id text NOT NULL,
	generation integer NOT NULL CHECK (generation >= 1),
	version integer NOT NULL CHECK (version >= 1),
	status text NOT NULL,
	document text NOT NULL,
	stored_at text NOT NULL
)""",
    # Originals (``<attachment id>.blob``) cleanup must keep while an operation or a case needs them.
    """CREATE TABLE sync_protected_originals (
	attachment_id text NOT NULL,
	sha256 text NOT NULL CHECK (length(sha256) = 64),
	byte_size integer NOT NULL CHECK (byte_size >= 0),
	holder_kind text NOT NULL CHECK (holder_kind IN ('operation', 'case')),
	holder_id text NOT NULL,
	PRIMARY KEY (attachment_id, holder_kind, holder_id)
)""",
    # Local objects that cannot be published as they are.
    f"""CREATE TABLE sync_integrity_reports (
	kind text NOT NULL CHECK (kind IN ({KINDS})),
	object_id text NOT NULL,
	problem text NOT NULL,
	detail text,
	reported_at text NOT NULL,
	PRIMARY KEY (kind, object_id, problem)
)""",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")
