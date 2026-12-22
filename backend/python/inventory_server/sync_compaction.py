"""Device confirmations and feed compaction of the sync service.

A device confirms the feed position it durably applied and the highest operation sequence whose
answer it stored (``contracts/sync/spec.md`` section 11.6). Both bounds only move forward; receipts at
or below the sequence bound are deleted.

Compaction keeps every feed entry a relevant device may still need: ``retained_after`` advances to the
lowest confirmed position of the devices of the current generation that are not revoked and confirmed
within the retention period, and at least past every entry older than the retention period. Entries
up to ``retained_after`` are deleted, and an attachment whose deletion entry goes with them releases
its original. Objects (also tombstones), cases with their file references and receipts above a
device's lower bound stay; receipts of revoked devices are deleted. Each account is compacted in its
own short account transaction.
"""

import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, and_, delete, func, select, update

from inventory_domain.identity import timestamp
from inventory_domain.sync.protocol import check_cursor

from . import devices, replacements
from .devices import Device
from .files import remove_references
from .schema import account_data, devices as device_rows, feed_entries, objects, sync_devices, sync_receipts
from .store import GenerationChanged, account_transaction
from .sync_service import COUNTER_MAX, Answer, decode_cursor, error, feed_state, read_connection

logger = logging.getLogger("inventory_server.sync")
COMPACTION_INTERVAL_SECONDS = 600


def confirm(engine: Engine, device: Device, message: dict[str, Any]) -> Answer:
    """Advance the device's confirmed feed position and receipt lower bound (``{"cursor", "sequence"}``).

    Returns:
        ``ok`` with the device's ``position`` and ``lower_bound`` after the confirmation; cursor errors
        as for the feed (``cursor-expired`` excepted: an old position changes nothing), ``unknown-device``,
        ``invalid-message`` for a sequence above the last applied one, or ``busy`` while a replacement of
        the account backs up and activates.

    Raises:
        DeviceRevoked: The device was revoked or its account locked meanwhile.
    """
    cursor, sequence = decode_cursor(message.get("cursor")), message.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or not 0 <= sequence <= COUNTER_MAX:
        return error("invalid-message")
    with read_connection(engine) as connection:
        state = feed_state(connection, device.account_id)
    if cursor is None:
        return error("invalid-cursor", **state.diagnostics())
    try:
        with account_transaction(engine, device.account_id, state.generation) as transaction:
            devices.require_device(transaction.connection, device.account_id, device.id)
            if replacements.running(transaction.connection, device.account_id):
                return replacements.busy()
            retained_after = transaction.connection.execute(
                select(account_data.c.retained_after).where(account_data.c.account_id == device.account_id)
            ).scalar_one()
            diagnostics = {"head": transaction.head, "retained_after": retained_after}
            decision = check_cursor(cursor, {**state.as_feed(), "head": transaction.head, "retained_after": 0})
            if decision["status"] != "ok":
                return Answer(decision | diagnostics)
            key = (
                sync_devices.c.account_id == device.account_id, sync_devices.c.device_id == device.id,
                sync_devices.c.generation == state.generation,
            )
            row = transaction.connection.execute(
                select(sync_devices.c.last_sequence, sync_devices.c.lower_bound, sync_devices.c.confirmed_position).where(*key)
            ).one_or_none()
            if row is None:
                return error("unknown-device")
            if sequence > row.last_sequence:
                return error("invalid-message")
            position = max(row.confirmed_position, cursor["position"])
            lower_bound = max(row.lower_bound, sequence)
            transaction.connection.execute(
                update(sync_devices).where(*key).values(
                    confirmed_position=position, lower_bound=lower_bound, confirmed_at=timestamp(),
                )
            )
            transaction.connection.execute(delete(sync_receipts).where(
                sync_receipts.c.account_id == device.account_id, sync_receipts.c.device_id == device.id,
                sync_receipts.c.generation == state.generation, sync_receipts.c.sequence <= lower_bound,
            ))
    except GenerationChanged as changed:
        return error("generation-changed", generation=changed.current)
    return Answer({"status": "ok", "position": position, "lower_bound": lower_bound})


def _text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compact_account(engine: Engine, account_id: str, retention_days: int, now: datetime | None = None) -> int:
    """Compact the feed of one account; return its ``retained_after`` afterwards.

    Args:
        retention_days: Entries older than this are dropped, and devices that did not confirm within
            it no longer hold entries.
        now: The current time (for tests).
    """
    cutoff = _text((now or datetime.now(UTC)) - timedelta(days=retention_days))
    with read_connection(engine) as connection:
        generation = feed_state(connection, account_id).generation
    with account_transaction(engine, account_id, generation) as transaction:
        connection, head = transaction.connection, transaction.head
        retained_after = connection.execute(
            select(account_data.c.retained_after).where(account_data.c.account_id == account_id)
        ).scalar_one()
        held = connection.execute(
            select(func.min(sync_devices.c.confirmed_position))
            .join(device_rows, device_rows.c.id == sync_devices.c.device_id)
            .where(
                sync_devices.c.account_id == account_id, sync_devices.c.generation == generation,
                device_rows.c.revoked_at.is_(None), sync_devices.c.confirmed_at >= cutoff,
            )
        ).scalar_one()
        expired = connection.execute(
            select(func.max(feed_entries.c.position)).where(
                feed_entries.c.account_id == account_id, feed_entries.c.generation == generation,
                feed_entries.c.committed_at < cutoff,
            )
        ).scalar_one()
        target = min(head, max(retained_after, head if held is None else held, expired or 0))
        if target > retained_after:
            in_range = and_(
                feed_entries.c.account_id == account_id, feed_entries.c.generation == generation,
                feed_entries.c.position <= target,
            )
            later = (
                select(feed_entries.c.object_id).where(
                    feed_entries.c.account_id == account_id, feed_entries.c.generation == generation,
                    feed_entries.c.kind == "attachment", feed_entries.c.position > target,
                )
            )
            # Attachments that are deleted now and whose last entry (their deletion) is being dropped.
            released = connection.execute(
                select(objects.c.id).distinct()
                .join(feed_entries, and_(
                    feed_entries.c.account_id == objects.c.account_id, feed_entries.c.kind == objects.c.kind,
                    feed_entries.c.object_id == objects.c.id,
                ))
                .where(in_range, objects.c.account_id == account_id, objects.c.kind == "attachment",
                       objects.c.deleted == 1, objects.c.id.not_in(later))
            ).scalars().all()
            connection.execute(delete(feed_entries).where(in_range))
            connection.execute(update(account_data).where(account_data.c.account_id == account_id).values(retained_after=target))
            remove_references(connection, account_id, "attachment", sorted(released))
            retained_after = target
        revoked = select(device_rows.c.id).where(device_rows.c.account_id == account_id, device_rows.c.revoked_at.is_not(None))
        connection.execute(delete(sync_receipts).where(
            sync_receipts.c.account_id == account_id, sync_receipts.c.device_id.in_(revoked),
        ))
    return retained_after


def compact(engine: Engine, retention_days: int, now: datetime | None = None) -> None:
    """Compact the feed of every account, each in its own transaction; a failed account is logged and skipped."""
    with engine.connect() as connection:
        accounts = connection.execute(select(account_data.c.account_id)).scalars().all()
    for account_id in accounts:
        try:
            compact_account(engine, account_id, retention_days, now)
        except Exception:
            logger.exception("Feed compaction failed", extra={"account": account_id})


def maintain(engine: Engine, retention_days: int, stop: threading.Event, interval: float = COMPACTION_INTERVAL_SECONDS) -> None:
    """Run :func:`compact` every ``interval`` seconds until ``stop`` is set."""
    while not stop.wait(interval):
        compact(engine, retention_days)
