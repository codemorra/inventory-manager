"""Paired devices: pairing codes, device credentials, rotation, revocation and the write-time check.

A pairing code is created for one account by the operator CLI, is valid for ten minutes,
works once and carries 80 random bits, written as four groups of four base32 characters. Redeeming
it creates a device with a UUID and a 256-bit secret that is returned once; the device then sends
``Authorization: Bearer <device-id>.<secret>``. Codes and secrets are stored only as SHA-256 check
values; diagnostics show IDs, names and times only.

Rotation has two phases so a lost response cannot lock a device out: the new secret is stored as
pending and becomes the only valid one when the device first uses it; until then the old one keeps
working. A device of a locked account does not authenticate but stays paired. Because a request is
authenticated before it writes, :func:`require_device` re-checks the device inside the account write
transaction and locks its row, so a revocation or lock committed meanwhile refuses the write and a
later one waits until the write is committed.

A device restored by a full restore without a usable current database is suspended: it does not
authenticate or write until the operator resumes it (:func:`resume`) or it is paired again.
"""

import base64
import hashlib
import hmac
import re
import secrets
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, Engine, delete, insert, select, update

from inventory_domain.identity import new_id

from .accounts import FORBIDDEN_CATEGORIES, AccountError
from .database import write_connection
from .schema import account_profiles, devices, pairing_codes

PAIRING_LIFETIME = timedelta(minutes=10)
TOUCH_INTERVAL = timedelta(minutes=5)
NAME_LENGTH = (1, 100)
BEARER = re.compile(r"Bearer ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.([A-Za-z0-9_-]{43})\Z")


def check_value(secret: str) -> str:
    """The stored SHA-256 check value (hex) of a pairing code or device secret."""
    return hashlib.sha256(secret.encode()).hexdigest()


class DeviceRevoked(Exception):
    """The device was revoked or its account locked or deleted after the request was authenticated."""


def _now() -> datetime:
    return datetime.now(UTC)


def _text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Device:
    """A device as diagnostics may show it; never its secret or check values."""

    id: str
    account_id: str
    name: str
    created_at: str
    last_seen_at: str | None
    revoked_at: str | None
    suspended_at: str | None = None


@dataclass(frozen=True, slots=True)
class Paired:
    """A new device; ``credential`` (``<device-id>.<secret>``) exists only here."""

    device: Device
    credential: str


@dataclass(frozen=True, slots=True)
class PairingCode:
    """A new pairing code; ``code`` exists only here."""

    code: str
    expires_at: str


def normalize_device_name(value: str) -> str:
    """Return the NFC device name.

    Raises:
        AccountError: ``invalid_device_name`` outside 1–100 characters, with surrounding spaces or
            control or format characters.
    """
    name = unicodedata.normalize("NFC", value)
    low, high = NAME_LENGTH
    if (
        not low <= len(name) <= high or name != name.strip()
        or any(unicodedata.category(char) in FORBIDDEN_CATEGORIES for char in name)
    ):
        raise AccountError(
            "invalid_device_name", f"A device name has {low} to {high} characters, no surrounding spaces and no control characters."
        )
    return name


def _normalize_code(code: str) -> str:
    return code.replace("-", "").replace(" ", "").upper()


def _device(row) -> Device:
    return Device(row.id, row.account_id, row.name, row.created_at, row.last_seen_at, row.revoked_at, row.suspended_at)


def _secret() -> str:
    return secrets.token_urlsafe(32)


def create_pairing_code(engine: Engine, account_id: str) -> PairingCode:
    """Create a single-use code for the account; expired codes of the account are removed.

    Raises:
        AccountError: ``account_not_found``.
    """
    raw = base64.b32encode(secrets.token_bytes(10)).decode()
    now = _now()
    expires = _text(now + PAIRING_LIFETIME)
    with write_connection(engine) as connection, connection.begin():
        if connection.execute(select(account_profiles.c.account_id).where(account_profiles.c.account_id == account_id)).first() is None:
            raise AccountError("account_not_found", "The account does not exist.")
        connection.execute(delete(pairing_codes).where(
            pairing_codes.c.account_id == account_id, pairing_codes.c.expires_at <= _text(now),
        ))
        connection.execute(insert(pairing_codes).values(
            code_hash=check_value(raw), account_id=account_id, created_at=_text(now), expires_at=expires,
        ))
    return PairingCode("-".join(raw[index:index + 4] for index in range(0, 16, 4)), expires)


def redeem(engine: Engine, code: str, name: str) -> Paired | None:
    """Pair a new device with the code's account; the code is used up.

    Of concurrent redemptions of one code exactly one succeeds.

    Returns:
        The new device and its credential, or ``None`` for an unknown, used or expired code or a
        locked account.

    Raises:
        AccountError: ``invalid_device_name``.
    """
    name = normalize_device_name(name)
    now = _text(_now())
    with write_connection(engine) as connection, connection.begin():
        account_id = connection.execute(
            delete(pairing_codes).where(pairing_codes.c.code_hash == check_value(_normalize_code(code)))
            .returning(pairing_codes.c.account_id, pairing_codes.c.expires_at)
        ).one_or_none()
        if account_id is None or account_id.expires_at <= now:
            return None
        status = connection.execute(
            select(account_profiles.c.status).where(account_profiles.c.account_id == account_id.account_id)
        ).scalar_one_or_none()
        if status != "active":
            return None
        device_id, secret = new_id(), _secret()
        connection.execute(insert(devices).values(
            id=device_id, account_id=account_id.account_id, name=name, secret_hash=check_value(secret), created_at=now,
        ))
        row = connection.execute(select(devices).where(devices.c.id == device_id)).one()
    return Paired(_device(row), f"{device_id}.{secret}")


def authenticate(engine: Engine, authorization: str | None) -> Device | None:
    """The device of an ``Authorization: Bearer <device-id>.<secret>`` header, if it may act now.

    Using a pending secret makes it the only valid one. The last-use time is written at most every
    five minutes.
    """
    match = BEARER.fullmatch(authorization or "")
    if match is None:
        return None
    device_id, secret = match.groups()
    with engine.connect() as connection:
        row = connection.execute(
            select(devices, account_profiles.c.status)
            .join(account_profiles, account_profiles.c.account_id == devices.c.account_id)
            .where(devices.c.id == device_id)
        ).one_or_none()
    if row is None or row.revoked_at is not None or row.suspended_at is not None or row.status != "active":
        return None
    given = check_value(secret)
    current = hmac.compare_digest(given, row.secret_hash)
    pending = row.pending_secret_hash is not None and hmac.compare_digest(given, row.pending_secret_hash)
    if not current and not pending:
        return None
    device = _device(row)
    now = _now()
    stale = row.last_seen_at is None or now - datetime.fromisoformat(row.last_seen_at) >= TOUCH_INTERVAL
    if pending or stale:
        values = {"last_seen_at": _text(now)}
        condition = [devices.c.id == device_id, devices.c.revoked_at.is_(None)]
        if pending:
            values.update(secret_hash=given, pending_secret_hash=None)
            condition.append(devices.c.pending_secret_hash == given)
        with write_connection(engine) as connection, connection.begin():
            changed = connection.execute(update(devices).where(*condition).values(**values)).rowcount
        if pending and not changed:
            # Revoked, or promoted by a parallel request: decide again on the stored state.
            return authenticate(engine, authorization)
        device = replace(device, last_seen_at=_text(now))
    return device


def rotate(engine: Engine, device: Device) -> str:
    """Store a new pending secret for the device; it replaces an earlier pending one.

    Returns:
        The new credential ``<device-id>.<secret>``, valid once the device first uses it.

    Raises:
        DeviceRevoked: The device was revoked meanwhile.
    """
    secret = _secret()
    with write_connection(engine) as connection, connection.begin():
        changed = connection.execute(
            update(devices).where(devices.c.id == device.id, devices.c.revoked_at.is_(None))
            .values(pending_secret_hash=check_value(secret))
        ).rowcount
    if not changed:
        raise DeviceRevoked("The device was revoked.")
    return f"{device.id}.{secret}"


def list_devices(engine: Engine, account_id: str) -> list[Device]:
    """The account's devices, revoked ones included, oldest first."""
    with engine.connect() as connection:
        rows = connection.execute(
            select(devices).where(devices.c.account_id == account_id).order_by(devices.c.created_at, devices.c.id)
        ).all()
    return [_device(row) for row in rows]


def revoke(engine: Engine, account_id: str, device_id: str) -> Device:
    """Revoke a device of the account at once; its row stays for diagnostics.

    Raises:
        AccountError: ``device_not_found`` (also for another account's device).
    """
    with write_connection(engine) as connection, connection.begin():
        connection.execute(
            update(devices).where(
                devices.c.id == device_id, devices.c.account_id == account_id, devices.c.revoked_at.is_(None),
            ).values(revoked_at=_text(_now()), pending_secret_hash=None)
        )
        row = connection.execute(
            select(devices).where(devices.c.id == device_id, devices.c.account_id == account_id)
        ).one_or_none()
    if row is None:
        raise AccountError("device_not_found", "The device does not exist.")
    return _device(row)


def resume(engine: Engine, account_id: str, device_id: str) -> Device:
    """Let a suspended device of the account authenticate again with its existing credential.

    Raises:
        AccountError: ``device_not_found`` (also for another account's device), ``device_revoked``,
            ``device_not_suspended``.
    """
    with write_connection(engine) as connection, connection.begin():
        row = connection.execute(
            select(devices).where(devices.c.id == device_id, devices.c.account_id == account_id)
        ).one_or_none()
        if row is None:
            raise AccountError("device_not_found", "The device does not exist.")
        if row.revoked_at is not None:
            raise AccountError("device_revoked", "The device is revoked; pair it again instead.")
        if row.suspended_at is None:
            raise AccountError("device_not_suspended", "The device is not suspended.")
        connection.execute(update(devices).where(devices.c.id == device_id).values(suspended_at=None))
    return replace(_device(row), suspended_at=None)


def require_device(connection: Connection, account_id: str, device_id: str) -> None:
    """Re-check inside the account write transaction that the device may still write.

    Locks the device and account rows until commit (PostgreSQL; SQLite's write lock covers it), so a
    revocation or lock either committed before and refuses the write, or waits until it is committed.

    Raises:
        DeviceRevoked: The device is revoked or suspended, belongs to another account, or its account is
            locked or gone.
    """
    row = connection.execute(
        select(devices.c.revoked_at, devices.c.suspended_at, account_profiles.c.status)
        .join(account_profiles, account_profiles.c.account_id == devices.c.account_id)
        .where(devices.c.id == device_id, devices.c.account_id == account_id)
        .with_for_update(read=True)
    ).one_or_none()
    if row is None or row.revoked_at is not None or row.suspended_at is not None or row.status != "active":
        raise DeviceRevoked("The device may no longer write to this account.")
