"""Schema family of the Sync server (SQLAlchemy Core).

The same tables exist on SQLite (exactly one account) and PostgreSQL (one or more accounts); the
migration chain in ``migrations/`` creates them. Every row below an account carries ``account_id``
and every relation is a composite key including it, so no reference can cross accounts, whatever
writes the row. Identifiers are 36-character lowercase UUID text, as in Local, so Local data can
move in without conversion; times are UTC ISO-8601 text with milliseconds.
"""

from sqlalchemy import (
    BigInteger, CheckConstraint, Column, ForeignKeyConstraint, Index, Integer, MetaData, PrimaryKeyConstraint, String,
    Table, Text, UniqueConstraint, text,
)

# Bumped only when the schema family changes incompatibly; a database of another family is refused.
SCHEMA_FAMILY = 1
# Object kinds in their business order; ``case`` holds the open and resolved cases of the merge (migration 0006).
OBJECT_KINDS = ("group", "inventory", "field", "option", "template", "item", "attachment", "case")
SQLITE_SINGLE_ACCOUNT_INDEX = "uq_accounts_single_account"

metadata = MetaData()


server_identity = Table(
    "server_identity", metadata,
    Column("singleton", Integer, nullable=False),
    Column("id", String(36), nullable=False),
    Column("schema_family", Integer, nullable=False),
    Column("created_at", String(24), nullable=False),
    PrimaryKeyConstraint("singleton", name="pk_server_identity"),
    UniqueConstraint("id", name="uq_server_identity_id"),
    CheckConstraint("singleton = 1", name="ck_server_identity_singleton"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_server_identity_uuid"),
    CheckConstraint("schema_family >= 1", name="ck_server_identity_family"),
)

accounts = Table(
    "accounts", metadata,
    Column("id", String(36), nullable=False),
    Column("created_at", String(24), nullable=False),
    PrimaryKeyConstraint("id", name="pk_accounts"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_accounts_uuid"),
)

account_data = Table(
    "account_data", metadata,
    Column("account_id", String(36), nullable=False),
    Column("data_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("feed_head", Integer, nullable=False),
    Column("retained_after", Integer, nullable=False),
    PrimaryKeyConstraint("account_id", name="pk_account_data"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_account_data_account"),
    UniqueConstraint("data_id", name="uq_account_data_data_id"),
    CheckConstraint("length(data_id) = 36 AND data_id = lower(data_id)", name="ck_account_data_uuid"),
    CheckConstraint("generation >= 1", name="ck_account_data_generation"),
    CheckConstraint("feed_head >= 0", name="ck_account_data_head"),
    CheckConstraint("retained_after >= 0 AND retained_after <= feed_head", name="ck_account_data_retained"),
)

# The confirmed state of an account (migration 0006): one canonical document per object, its content
# hash and revision; deleted objects keep a tombstone document. Every confirmed change is one feed
# entry with the documents before and after it; ``commit_start`` is the first position of its commit.
objects = Table(
    "objects", metadata,
    Column("account_id", String(36), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("id", String(36), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("deleted", Integer, nullable=False, server_default="0"),
    Column("document", Text, nullable=False),
    Column("content_hash", String(64), nullable=False),
    PrimaryKeyConstraint("account_id", "kind", "id", name="pk_objects"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_objects_account"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_objects_uuid"),
    CheckConstraint("kind IN (" + ", ".join(f"'{kind}'" for kind in OBJECT_KINDS) + ")", name="ck_objects_kind"),
    CheckConstraint("revision >= 1", name="ck_objects_revision"),
    CheckConstraint("deleted IN (0, 1)", name="ck_objects_deleted"),
    CheckConstraint("length(content_hash) = 64", name="ck_objects_hash"),
)

feed_entries = Table(
    "feed_entries", metadata,
    Column("account_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("position", Integer, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("object_id", String(36), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("commit_start", Integer, nullable=False),
    Column("before_document", Text),
    Column("after_document", Text, nullable=False),
    Column("committed_at", String(24), nullable=False),
    PrimaryKeyConstraint("account_id", "generation", "position", name="pk_feed_entries"),
    ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_feed_entries_account_data"),
    ForeignKeyConstraint(
        ["account_id", "kind", "object_id"], ["objects.account_id", "objects.kind", "objects.id"],
        name="fk_feed_entries_object",
    ),
    CheckConstraint("generation >= 1", name="ck_feed_entries_generation"),
    CheckConstraint("position >= 1", name="ck_feed_entries_position"),
    CheckConstraint("revision >= 1", name="ck_feed_entries_revision"),
    CheckConstraint("commit_start >= 1 AND commit_start <= position", name="ck_feed_entries_commit"),
    Index("ix_feed_entries_object", "account_id", "generation", "kind", "object_id", "position"),
)

# Accounts and devices (migrations 0003 and later).

STATUSES = ("active", "locked")

account_profiles = Table(
    "account_profiles", metadata,
    Column("account_id", String(36), nullable=False),
    Column("name", Text, nullable=False),
    Column("name_key", Text, nullable=False),
    Column("status", String(8), nullable=False),
    Column("updated_at", String(24), nullable=False),
    PrimaryKeyConstraint("account_id", name="pk_account_profiles"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_account_profiles_account"),
    UniqueConstraint("name_key", name="uq_account_profiles_name_key"),
    CheckConstraint("status IN ('active', 'locked')", name="ck_account_profiles_status"),
)

devices = Table(
    "devices", metadata,
    Column("id", String(36), nullable=False),
    Column("account_id", String(36), nullable=False),
    Column("name", Text, nullable=False),
    Column("secret_hash", String(64), nullable=False),
    Column("pending_secret_hash", String(64)),
    Column("created_at", String(24), nullable=False),
    Column("last_seen_at", String(24)),
    Column("revoked_at", String(24)),
    # Set by a full restore without a usable current database (migration 0007); cleared by ``device resume``.
    Column("suspended_at", String(24)),
    PrimaryKeyConstraint("id", name="pk_devices"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_devices_account"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_devices_uuid"),
    CheckConstraint(
        "length(secret_hash) = 64 AND (pending_secret_hash IS NULL OR length(pending_secret_hash) = 64)",
        name="ck_devices_secret_hash",
    ),
    Index("ix_devices_account", "account_id"),
)

pairing_codes = Table(
    "pairing_codes", metadata,
    Column("code_hash", String(64), nullable=False),
    Column("account_id", String(36), nullable=False),
    Column("created_at", String(24), nullable=False),
    Column("expires_at", String(24), nullable=False),
    PrimaryKeyConstraint("code_hash", name="pk_pairing_codes"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_pairing_codes_account"),
    CheckConstraint("length(code_hash) = 64", name="ck_pairing_codes_hash"),
    Index("ix_pairing_codes_account", "account_id"),
)


# Originals (migration 0005): instances hold the bytes below ``data/originals/<account>/files/``,
# uploads stage them below ``…/staging/``, references keep an instance from being released.

FILE_STATES = ("pending", "published", "releasing")
HOLDER_KINDS = ("attachment", "upload", "case", "backup")

file_instances = Table(
    "file_instances", metadata,
    Column("account_id", String(36), nullable=False),
    Column("id", String(36), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("byte_size", BigInteger, nullable=False),
    Column("state", String(9), nullable=False),
    Column("created_at", String(24), nullable=False),
    PrimaryKeyConstraint("account_id", "id", name="pk_file_instances"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_file_instances_account"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_file_instances_uuid"),
    CheckConstraint("length(sha256) = 64 AND sha256 = lower(sha256)", name="ck_file_instances_sha256"),
    CheckConstraint("byte_size >= 0", name="ck_file_instances_size"),
    CheckConstraint("state IN ('pending', 'published', 'releasing')", name="ck_file_instances_state"),
    # At most one published instance per content and account; a released one may coexist with its successor.
    Index(
        "uq_file_instances_published", "account_id", "sha256", unique=True,
        sqlite_where=text("state = 'published'"), postgresql_where=text("state = 'published'"),
    ),
    Index("ix_file_instances_state", "account_id", "state"),
)

file_uploads = Table(
    "file_uploads", metadata,
    Column("account_id", String(36), nullable=False),
    Column("id", String(36), nullable=False),
    Column("device_id", String(36), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("byte_size", BigInteger, nullable=False),
    Column("received", BigInteger, nullable=False),
    Column("created_at", String(24), nullable=False),
    Column("expires_at", String(24), nullable=False),
    PrimaryKeyConstraint("account_id", "id", name="pk_file_uploads"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_file_uploads_account"),
    ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_file_uploads_device"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_file_uploads_uuid"),
    CheckConstraint("length(sha256) = 64 AND sha256 = lower(sha256)", name="ck_file_uploads_sha256"),
    CheckConstraint("received >= 0 AND received <= byte_size", name="ck_file_uploads_received"),
    Index("ix_file_uploads_device", "account_id", "device_id"),
    Index("ix_file_uploads_expiry", "expires_at"),
)

file_references = Table(
    "file_references", metadata,
    Column("account_id", String(36), nullable=False),
    Column("instance_id", String(36), nullable=False),
    Column("holder_kind", String(10), nullable=False),
    Column("holder_id", String(36), nullable=False),
    Column("expires_at", String(24)),
    PrimaryKeyConstraint("account_id", "instance_id", "holder_kind", "holder_id", name="pk_file_references"),
    ForeignKeyConstraint(
        ["account_id", "instance_id"], ["file_instances.account_id", "file_instances.id"], name="fk_file_references_instance",
    ),
    CheckConstraint(
        "holder_kind IN (" + ", ".join(f"'{kind}'" for kind in HOLDER_KINDS) + ")", name="ck_file_references_kind",
    ),
    Index("ix_file_references_holder", "account_id", "holder_kind", "holder_id"),
    Index("ix_file_references_expiry", "expires_at"),
)


# Sync state of a device per account data generation (migration 0006): the last applied operation
# sequence, the receipt lower bound and the feed position the device confirmed it applied.
sync_devices = Table(
    "sync_devices", metadata,
    Column("account_id", String(36), nullable=False),
    Column("device_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("last_sequence", BigInteger, nullable=False),
    Column("lower_bound", BigInteger, nullable=False),
    Column("confirmed_position", Integer, nullable=False),
    Column("confirmed_at", String(24)),
    PrimaryKeyConstraint("account_id", "device_id", "generation", name="pk_sync_devices"),
    ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_sync_devices_account_data"),
    ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_sync_devices_device"),
    CheckConstraint("generation >= 1", name="ck_sync_devices_generation"),
    CheckConstraint("lower_bound >= 0 AND lower_bound <= last_sequence", name="ck_sync_devices_sequence"),
    CheckConstraint("confirmed_position >= 0", name="ck_sync_devices_position"),
)

# The stored response of every applied device operation above the device's lower bound.
sync_receipts = Table(
    "sync_receipts", metadata,
    Column("account_id", String(36), nullable=False),
    Column("device_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("sequence", BigInteger, nullable=False),
    Column("payload_sha256", String(64), nullable=False),
    Column("response", Text, nullable=False),
    PrimaryKeyConstraint("account_id", "device_id", "generation", "sequence", name="pk_sync_receipts"),
    ForeignKeyConstraint(
        ["account_id", "device_id", "generation"],
        ["sync_devices.account_id", "sync_devices.device_id", "sync_devices.generation"], name="fk_sync_receipts_device",
    ),
    CheckConstraint("sequence >= 1", name="ck_sync_receipts_sequence"),
    CheckConstraint("length(payload_sha256) = 64", name="ck_sync_receipts_hash"),
)


# Scheduled full backups (migration 0008): the settings and the state of the last run; no row means the
# disabled default. Server-level configuration, never part of a backup archive.
backup_schedule = Table(
    "backup_schedule", metadata,
    Column("singleton", Integer, nullable=False),
    Column("enabled", Integer, nullable=False),
    Column("frequency", String(6), nullable=False),
    Column("hours", Integer),
    Column("time_of_day", String(5), nullable=False),
    Column("weekday", Integer),
    Column("directory", Text),
    Column("max_count", Integer),
    Column("max_age_days", Integer),
    Column("updated_at", String(24), nullable=False),
    Column("last_run_at", String(24)),
    Column("last_result", String(7)),
    Column("last_error", Text),
    Column("last_success_at", String(24)),
    Column("last_backup", Text),
    PrimaryKeyConstraint("singleton", name="pk_backup_schedule"),
    CheckConstraint("singleton = 1", name="ck_backup_schedule_singleton"),
    CheckConstraint("enabled IN (0, 1)", name="ck_backup_schedule_enabled"),
    CheckConstraint("frequency IN ('daily', 'weekly', 'hours')", name="ck_backup_schedule_frequency"),
    CheckConstraint("hours IS NULL OR (hours >= 1 AND hours <= 168)", name="ck_backup_schedule_hours"),
    CheckConstraint("weekday IS NULL OR (weekday >= 0 AND weekday <= 6)", name="ck_backup_schedule_weekday"),
    CheckConstraint("max_count IS NULL OR max_count >= 1", name="ck_backup_schedule_count"),
    CheckConstraint("max_age_days IS NULL OR max_age_days >= 1", name="ck_backup_schedule_age"),
    CheckConstraint("last_result IS NULL OR last_result IN ('success', 'failure')", name="ck_backup_schedule_result"),
)


# Replacements of account data by a device (migration 0010, sync contract section 11.7): the record with
# the binding and head it was started against, its staged pages and documents. Server state, never part
# of a backup archive; a restore leaves none.
REPLACEMENT_STATES = ("staging", "backing-up", "activated", "failed")
REPLACEMENT_REASONS = ("backup-failed", "precondition-failed", "interrupted")

replacements = Table(
    "replacements", metadata,
    Column("account_id", String(36), nullable=False),
    Column("id", String(36), nullable=False),
    Column("device_id", String(36), nullable=False),
    Column("data_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("head", Integer, nullable=False),
    Column("state", String(10), nullable=False),
    Column("reason", String(19)),
    Column("new_generation", Integer),
    Column("created_at", String(24), nullable=False),
    Column("updated_at", String(24), nullable=False),
    Column("expires_at", String(24), nullable=False),
    PrimaryKeyConstraint("account_id", "id", name="pk_replacements"),
    ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_replacements_account_data"),
    ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_replacements_device"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_replacements_uuid"),
    CheckConstraint("generation >= 1 AND head >= 0", name="ck_replacements_binding"),
    CheckConstraint("state IN ('staging', 'backing-up', 'activated', 'failed')", name="ck_replacements_state"),
    CheckConstraint(
        "(state = 'failed') = (reason IS NOT NULL) AND (state = 'activated') = (new_generation IS NOT NULL)",
        name="ck_replacements_outcome",
    ),
    CheckConstraint(
        "reason IS NULL OR reason IN ('backup-failed', 'precondition-failed', 'interrupted')",
        name="ck_replacements_reason",
    ),
    Index("ix_replacements_device", "account_id", "device_id"),
    Index("ix_replacements_expiry", "expires_at"),
)

replacement_pages = Table(
    "replacement_pages", metadata,
    Column("account_id", String(36), nullable=False),
    Column("replacement_id", String(36), nullable=False),
    Column("page", Integer, nullable=False),
    Column("objects", Integer, nullable=False),
    # Content hash of the page's document list, to recognize a page sent again.
    Column("content_hash", String(64), nullable=False),
    PrimaryKeyConstraint("account_id", "replacement_id", "page", name="pk_replacement_pages"),
    ForeignKeyConstraint(
        ["account_id", "replacement_id"], ["replacements.account_id", "replacements.id"], name="fk_replacement_pages_replacement",
    ),
    CheckConstraint("page >= 1 AND objects >= 0", name="ck_replacement_pages_page"),
    CheckConstraint("length(content_hash) = 64", name="ck_replacement_pages_hash"),
)

replacement_documents = Table(
    "replacement_documents", metadata,
    Column("account_id", String(36), nullable=False),
    Column("replacement_id", String(36), nullable=False),
    Column("object_id", String(36), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("page", Integer, nullable=False),
    Column("document", Text, nullable=False),
    Column("content_hash", String(64), nullable=False),
    PrimaryKeyConstraint("account_id", "replacement_id", "object_id", name="pk_replacement_documents"),
    ForeignKeyConstraint(
        ["account_id", "replacement_id", "page"],
        ["replacement_pages.account_id", "replacement_pages.replacement_id", "replacement_pages.page"],
        name="fk_replacement_documents_page",
    ),
    CheckConstraint("length(object_id) = 36 AND object_id = lower(object_id)", name="ck_replacement_documents_uuid"),
    CheckConstraint("length(content_hash) = 64", name="ck_replacement_documents_hash"),
)
