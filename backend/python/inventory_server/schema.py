"""Schema family of the Sync and Full servers (SQLAlchemy Core).

The same tables exist on SQLite (exactly one account) and PostgreSQL (one or more accounts); the
migration chain in ``migrations/`` creates them. Every row below an account carries ``account_id``
and every relation is a composite key including it, so no reference can cross accounts, whatever
writes the row. Identifiers are 36-character lowercase UUID text, as in Local, so Local data can
move in without conversion; times are UTC ISO-8601 text with milliseconds.
"""

from sqlalchemy import (
    CheckConstraint, Column, ForeignKeyConstraint, Integer, MetaData, PrimaryKeyConstraint, String, Table, UniqueConstraint,
)

# Bumped only when the schema family changes incompatibly; a database of another family is refused.
SCHEMA_FAMILY = 1
OBJECT_KINDS = ("group", "inventory", "field", "option", "template", "item", "attachment")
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

objects = Table(
    "objects", metadata,
    Column("account_id", String(36), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("id", String(36), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("deleted", Integer, nullable=False, server_default="0"),
    PrimaryKeyConstraint("account_id", "kind", "id", name="pk_objects"),
    ForeignKeyConstraint(["account_id"], ["accounts.id"], name="fk_objects_account"),
    CheckConstraint("length(id) = 36 AND id = lower(id)", name="ck_objects_uuid"),
    CheckConstraint("kind IN (" + ", ".join(f"'{kind}'" for kind in OBJECT_KINDS) + ")", name="ck_objects_kind"),
    CheckConstraint("revision >= 1", name="ck_objects_revision"),
    CheckConstraint("deleted IN (0, 1)", name="ck_objects_deleted"),
)

feed_entries = Table(
    "feed_entries", metadata,
    Column("account_id", String(36), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("position", Integer, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("object_id", String(36), nullable=False),
    Column("revision", Integer, nullable=False),
    PrimaryKeyConstraint("account_id", "generation", "position", name="pk_feed_entries"),
    ForeignKeyConstraint(["account_id"], ["account_data.account_id"], name="fk_feed_entries_account_data"),
    ForeignKeyConstraint(
        ["account_id", "kind", "object_id"], ["objects.account_id", "objects.kind", "objects.id"],
        name="fk_feed_entries_object",
    ),
    CheckConstraint("generation >= 1", name="ck_feed_entries_generation"),
    CheckConstraint("position >= 1", name="ck_feed_entries_position"),
    CheckConstraint("revision >= 1", name="ck_feed_entries_revision"),
)
