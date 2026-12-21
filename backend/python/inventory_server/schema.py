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

# Inventory domain (migration 0002): Local's tables with ``account_id`` in every key.

def _base(*extra: Column) -> list[Column]:
    return [
        Column("account_id", String(36), nullable=False), Column("id", Text, nullable=False),
        Column("created_at", Text, nullable=False), Column("updated_at", Text, nullable=False),
        Column("deleted_at", Text), *extra,
    ]


def _keys(table: str) -> list:
    return [
        PrimaryKeyConstraint("account_id", "id", name=f"pk_{table}"),
        ForeignKeyConstraint(["account_id"], ["accounts.id"], name=f"fk_{table}_account"),
    ]


def _parent(table: str, column: str, parent: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["account_id", column], [f"{parent}.account_id", f"{parent}.id"], name=f"fk_{table}_{column}"
    )


inventory_groups = Table(
    "inventory_groups", metadata, *_base(Column("name", Text, nullable=False)), *_keys("inventory_groups"),
)
inventories = Table(
    "inventories", metadata,
    *_base(
        Column("name", Text, nullable=False), Column("description", Text), Column("group_id", Text),
        Column("configuration_revision", BigInteger, nullable=False, server_default="1"),
    ),
    *_keys("inventories"), _parent("inventories", "group_id", "inventory_groups"),
    CheckConstraint("configuration_revision >= 1", name="ck_inventories_revision"),
    Index("ix_inventories_active_name", "account_id", "deleted_at", "name"),
)
inventory_fields = Table(
    "inventory_fields", metadata,
    *_base(
        Column("inventory_id", Text, nullable=False), Column("name", Text, nullable=False),
        Column("field_type", Text, nullable=False), Column("max_length", BigInteger),
        Column("position", BigInteger, nullable=False),
        Column("is_required", Integer, nullable=False, server_default="0"),
        Column("is_sortable", Integer, nullable=False, server_default="1"),
        Column("reuse_deleted_ids", Integer, nullable=False, server_default="0"),
        Column("last_assigned_id", BigInteger, nullable=False, server_default="0"),
    ),
    *_keys("inventory_fields"), _parent("inventory_fields", "inventory_id", "inventories"),
    CheckConstraint(
        "is_required IN (0, 1) AND is_sortable IN (0, 1) AND reuse_deleted_ids IN (0, 1)", name="ck_inventory_fields_flags"
    ),
    Index("ix_inventory_fields_active_position", "account_id", "inventory_id", "deleted_at", "position"),
)
inventory_field_options = Table(
    "inventory_field_options", metadata,
    *_base(
        Column("field_id", Text, nullable=False), Column("name", Text, nullable=False),
        Column("position", BigInteger, nullable=False),
    ),
    *_keys("inventory_field_options"), _parent("inventory_field_options", "field_id", "inventory_fields"),
    Index("ix_inventory_options_active_position", "account_id", "field_id", "deleted_at", "position"),
)
inventory_items = Table(
    "inventory_items", metadata,
    *_base(
        Column("inventory_id", Text, nullable=False), Column("revision", BigInteger, nullable=False, server_default="1"),
        Column("position", BigInteger, nullable=False, server_default="0"),
    ),
    *_keys("inventory_items"), _parent("inventory_items", "inventory_id", "inventories"),
    CheckConstraint("revision >= 1", name="ck_inventory_items_revision"),
    Index("ix_inventory_items_active_created", "account_id", "inventory_id", "deleted_at", "created_at"),
)
inventory_item_values = Table(
    "inventory_item_values", metadata,
    *_base(
        Column("item_id", Text, nullable=False), Column("field_id", Text, nullable=False), Column("value", Text),
        Column("ordinal", BigInteger, nullable=False),
    ),
    *_keys("inventory_item_values"), _parent("inventory_item_values", "item_id", "inventory_items"),
    _parent("inventory_item_values", "field_id", "inventory_fields"),
    UniqueConstraint("account_id", "ordinal", name="uq_inventory_item_values_ordinal"),
    Index("ix_inventory_values_item_active", "account_id", "item_id", "deleted_at"),
    Index("ix_inventory_values_field", "account_id", "field_id"),
)
inventory_templates = Table(
    "inventory_templates", metadata,
    *_base(
        Column("revision", BigInteger, nullable=False, server_default="1"), Column("name", Text, nullable=False),
        Column("description", Text), Column("fields", Text, nullable=False),
    ),
    *_keys("inventory_templates"),
    CheckConstraint("revision >= 1", name="ck_inventory_templates_revision"),
    Index("ix_inventory_templates_active_name", "account_id", "deleted_at", "name"),
)
inventory_attachments = Table(
    "inventory_attachments", metadata,
    *_base(
        Column("inventory_id", Text, nullable=False), Column("field_id", Text, nullable=False), Column("item_id", Text),
        Column("filename", Text, nullable=False), Column("media_type", Text, nullable=False),
        Column("byte_size", BigInteger, nullable=False), Column("sha256", Text),
        Column("storage_purged", Integer, nullable=False, server_default="0"), Column("ordinal", BigInteger, nullable=False),
    ),
    *_keys("inventory_attachments"), _parent("inventory_attachments", "inventory_id", "inventories"),
    _parent("inventory_attachments", "field_id", "inventory_fields"),
    _parent("inventory_attachments", "item_id", "inventory_items"),
    UniqueConstraint("account_id", "ordinal", name="uq_inventory_attachments_ordinal"),
    CheckConstraint("storage_purged IN (0, 1)", name="ck_inventory_attachments_purged"),
    Index("ix_inventory_attachments_item_active", "account_id", "item_id", "deleted_at"),
    Index("ix_inventory_attachments_field_active", "account_id", "field_id", "deleted_at"),
    Index("ix_inventory_attachments_cleanup", "account_id", "deleted_at", "storage_purged"),
)
inventory_views = Table(
    "inventory_views", metadata,
    Column("account_id", String(36), nullable=False), Column("inventory_id", Text, nullable=False),
    Column("revision", BigInteger, nullable=False, server_default="1"), Column("preferences", Text, nullable=False),
    PrimaryKeyConstraint("account_id", "inventory_id", name="pk_inventory_views"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_inventory_views_account"),
    ForeignKeyConstraint(
        ["account_id", "inventory_id"], ["inventories.account_id", "inventories.id"], name="fk_inventory_views_inventory",
        ondelete="CASCADE",
    ),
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
