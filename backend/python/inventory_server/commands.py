"""Operator commands of the Sync server (``bootstrap``, ``account …``, ``device …``, ``pairing-code create``,
``sync status``, ``backup …``, ``restore …``).

Commands work directly on the database through the account and device services. They take no root lock, so
they also work while the server runs, but they refuse a Local root, a missing database and a schema
that is not at this version's head; they never create or migrate anything. They hold the maintenance
lock shared (a backup holds it in ``backup`` mode), so none runs while a restore replaces the
database. ``restore`` instead needs the server stopped (see ``restores``). No output contains a secret.

Exit codes: 0 done, 1 refused or failed, 2 usage error.
"""

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from sqlalchemy import Engine, select

from . import accounts, backups, devices, restores, schedule, sync_service
from .accounts import Account, AccountError
from .configuration import ServerConfiguration
from .database import create_database_engine, schema_status
from .files import remove_account_files
from .root import ServerPaths, check_root, hold_maintenance_lock
from .schema import server_identity

REFUSED = 1


class Refused(Exception):
    """The command was refused before reaching an account service (exit code 1)."""


def add_commands(parser: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
    """Register the operator commands on ``parser``.

    Args:
        common: Parent parser with the options every command also accepts after its name.
    """
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", title="operator commands")
    commands.add_parser(
        "bootstrap", parents=[common], help="Create the first account on a server without accounts."
    ).add_argument("name")

    account = commands.add_parser("account", help="Manage accounts.")
    actions = account.add_subparsers(dest="action", metavar="ACTION", required=True)
    actions.add_parser("list", parents=[common], help="List all accounts.")
    show = actions.add_parser("show", parents=[common], help="Show one account.")
    show.add_argument("account", help="Account ID or name")
    actions.add_parser("create", parents=[common], help="Create a further account (PostgreSQL only).").add_argument("name")
    rename = actions.add_parser("rename", parents=[common], help="Change the account name.")
    rename.add_argument("account", help="Account ID or name")
    rename.add_argument("name", help="New name")
    for name, text in (("lock", "Block sync for all devices; data is kept."), ("unlock", "Allow sync again.")):
        actions.add_parser(name, parents=[common], help=text).add_argument("account", help="Account ID or name")
    remove = actions.add_parser("delete", parents=[common], help="Delete the account and all its data.")
    remove.add_argument("account", help="Account ID or name")
    remove.add_argument("--confirm", required=True, metavar="NAME", help="The account's name, repeated exactly")

    device = commands.add_parser("device", help="Manage the devices of an account.")
    device_actions = device.add_subparsers(dest="action", metavar="ACTION", required=True)
    device_actions.add_parser("list", parents=[common], help="List the account's devices.").add_argument(
        "account", help="Account ID or name"
    )
    revoke = device_actions.add_parser("revoke", parents=[common], help="Revoke a device at once.")
    revoke.add_argument("account", help="Account ID or name")
    revoke.add_argument("device", help="Device ID")
    resume = device_actions.add_parser(
        "resume", parents=[common], help="Let a device suspended by a restore authenticate again.",
    )
    resume.add_argument("account", help="Account ID or name")
    resume.add_argument("device", help="Device ID")

    pairing = commands.add_parser("pairing-code", help="Pair devices.")
    pairing_actions = pairing.add_subparsers(dest="action", metavar="ACTION", required=True)
    pairing_actions.add_parser(
        "create", parents=[common], help="Create a single-use pairing code, valid for ten minutes.",
    ).add_argument("account", help="Account ID or name")

    sync = commands.add_parser("sync", help="Inspect the sync state of an account.")
    sync_actions = sync.add_subparsers(dest="action", metavar="ACTION", required=True)
    sync_actions.add_parser(
        "status", parents=[common], help="Show the feed bounds, open cases and every device's sync state in the current generation.",
    ).add_argument("account", help="Account ID or name")

    backup = commands.add_parser("backup", help="Create, list and verify server backups.")
    backup_actions = backup.add_subparsers(dest="action", metavar="ACTION", required=True)
    create = backup_actions.add_parser("create", help="Write a backup while the server may run.")
    kinds = create.add_subparsers(dest="kind", metavar="KIND", required=True)
    full = kinds.add_parser("full", parents=[common], help="Back up every account with server identity and devices.")
    single = kinds.add_parser("account", parents=[common], help="Back up one account's data, without its devices.")
    single.add_argument("account", help="Account ID or name")
    listed = backup_actions.add_parser("list", parents=[common], help="List the backups in a directory.")
    for parser_ in (full, single, listed):
        parser_.add_argument("--directory", help="Backup directory (default: --backup-directory, else <root>/backups)")
    backup_actions.add_parser(
        "verify", parents=[common], help="Check a backup file completely; needs no database.",
    ).add_argument("file", help="Backup file")
    scheduled = backup_actions.add_parser("schedule", help="Scheduled full backups run by the server.")
    schedule_actions = scheduled.add_subparsers(dest="schedule_action", metavar="ACTION", required=True)
    schedule_actions.add_parser("show", parents=[common], help="Show the settings, the next run and the last result.")
    schedule_actions.add_parser("enable", parents=[common], help="Run scheduled backups.")
    schedule_actions.add_parser("disable", parents=[common], help="Stop scheduled backups; existing ones stay.")
    settings = schedule_actions.add_parser("set", parents=[common], help="Change settings; others stay.")
    settings.add_argument("--interval", choices=schedule.FREQUENCIES, help="daily, weekly or hours")
    settings.add_argument("--hours", type=int, help="Hours between runs for --interval hours (1-168)")
    settings.add_argument("--time", help="Local time of day HH:MM for daily and weekly runs")
    settings.add_argument("--weekday", choices=schedule.WEEKDAYS, help="Day of weekly runs")
    target = settings.add_mutually_exclusive_group()
    target.add_argument("--directory", help="Absolute directory of scheduled backups")
    target.add_argument("--default-directory", action="store_true", help="Use the server's backup directory")
    settings.add_argument("--max-count", type=int, help="Scheduled backups kept at most (0: no limit)")
    settings.add_argument("--max-age-days", type=int, help="Days scheduled backups are kept at most (0: no limit)")

    restore = commands.add_parser("restore", help="Restore a backup; the server must be stopped.")
    restore_actions = restore.add_subparsers(dest="kind", metavar="KIND", required=True)
    full_restore = restore_actions.add_parser(
        "full", parents=[common], help="Replace the whole server state; every device must read a new snapshot.",
    )
    full_restore.add_argument("file", help="Full backup file")
    full_restore.add_argument("--confirm", required=True, metavar="full", help="The word full")
    account_restore = restore_actions.add_parser(
        "account", parents=[common], help="Replace one existing account's data; its devices stay.",
    )
    account_restore.add_argument("account", help="Account ID or name")
    account_restore.add_argument("file", help="Account backup file of this account")
    account_restore.add_argument("--confirm", required=True, metavar="ACCOUNT_ID", help="The account's ID")


def _open(configuration: ServerConfiguration) -> Engine:
    """Return an engine on the server database after the root and schema checks; creates nothing."""
    paths = ServerPaths(configuration.root)
    check_root(paths)
    if configuration.database_url is None and not paths.database.is_file():
        raise Refused("The server database does not exist; start the server once to create it.")
    engine = create_database_engine(paths, configuration.database_url)
    status = schema_status(engine)
    if status != "ok":
        engine.dispose()
        if status == "missing":
            raise Refused("The database has no server schema; start the server once to create it.")
        raise Refused("The database schema does not match this version; start this version's server to upgrade it.")
    return engine


def _describe(account: Account) -> str:
    return "\n".join((
        f"id: {account.id}", f"name: {account.name}", f"status: {account.status}", f"created: {account.created_at}",
    ))


def _directory(args: argparse.Namespace, configuration: ServerConfiguration) -> Path:
    if args.directory is not None:
        return Path(os.path.abspath(args.directory))
    return backups.backup_directory(ServerPaths(configuration.root), configuration.backup_directory)


def verify(file: str, stdout: TextIO) -> None:
    """Run ``backup verify``: check the archive completely and describe it.

    Raises:
        BackupError: The archive is damaged or incompatible, naming the first failing member.
        OSError: The file cannot be read.
    """
    manifest = backups.verify_backup(Path(file))
    print(
        f"Verified {file}: {manifest['kind']} backup ({manifest['origin']}) of {len(manifest['accounts'])} account(s), "
        f"{len(manifest['members'])} members, {manifest['dialect']}, schema {manifest['schema_revision']}, "
        f"created {manifest['created_at']}.",
        file=stdout,
    )


def run(args: argparse.Namespace, configuration: ServerConfiguration, stdout: TextIO) -> None:
    """Run the parsed operator command and print its result to ``stdout``.

    Raises:
        Refused, AccountError, BackupError: The command was not carried out.
        OSError, ValueError, sqlite3.Error, SQLAlchemyError: The root or database cannot be used
            (``MaintenanceBusy``, a ``ValueError``, while a restore runs).
    """
    paths = ServerPaths(configuration.root)
    if args.command == "restore":
        _restore(args, configuration, stdout)
        return
    if args.command == "backup" and args.action == "list":
        check_root(paths)
        _print_backups(backups.list_backups(_directory(args, configuration)), stdout)
        return
    engine = _open(configuration)
    try:
        # ``account delete`` removes account backups, so no backup may write one meanwhile.
        deleting = args.command == "account" and args.action == "delete"
        backing_up = args.command == "backup" and args.action == "create"
        with hold_maintenance_lock(paths, "backup" if backing_up or deleting else "command"):
            _run(args, configuration, engine, stdout)
    finally:
        engine.dispose()


def _run(args: argparse.Namespace, configuration: ServerConfiguration, engine: Engine, stdout: TextIO) -> None:
    if args.command == "backup" and args.action == "schedule":
        _schedule(args, configuration, engine, stdout)
        return
    if args.command == "backup":
        account_id = accounts.find_account(engine, args.account).id if args.kind == "account" else None
        created = backups.create_backup(
            engine, ServerPaths(configuration.root), _directory(args, configuration), args.kind, account_id,
            free_space_reserve=configuration.free_space_reserve,
        )
        print(
            f"Created {created.kind} backup {created.path} (accounts: {len(created.accounts)}, "
            f"originals: {created.originals}, bytes: {created.byte_size}).",
            file=stdout,
        )
        return
    if args.command == "bootstrap":
        print(_describe(accounts.bootstrap(engine, args.name)), file=stdout)
        return
    if args.command == "account" and args.action == "list":
        print("id\tname\tstatus", file=stdout)
        for account in accounts.list_accounts(engine):
            print(f"{account.id}\t{account.name}\t{account.status}", file=stdout)
        return
    if args.command == "account" and args.action == "create":
        print(_describe(accounts.create_account(engine, args.name)), file=stdout)
        return
    account = accounts.find_account(engine, args.account)
    if args.command == "device":
        if args.action == "list":
            print("id\tname\tcreated\tlast seen\trevoked\tsuspended", file=stdout)
            for item in devices.list_devices(engine, account.id):
                print(
                    f"{item.id}\t{item.name}\t{item.created_at}\t{item.last_seen_at or '-'}\t{item.revoked_at or '-'}\t"
                    f"{item.suspended_at or '-'}",
                    file=stdout,
                )
        elif args.action == "resume":
            resumed = devices.resume(engine, account.id, args.device)
            print(f"Resumed device {resumed.id} ({resumed.name}) of account {account.id}.", file=stdout)
        else:
            revoked = devices.revoke(engine, account.id, args.device)
            print(f"Revoked device {revoked.id} ({revoked.name}) of account {account.id}.", file=stdout)
        return
    if args.command == "sync":
        _print_sync_status(sync_service.sync_status(engine, account.id), stdout)
        return
    if args.command == "pairing-code":
        created = devices.create_pairing_code(engine, account.id)
        print(f"Pairing code for {account.name}: {created.code} (valid until {created.expires_at})", file=stdout)
        return
    match args.action:
        case "show":
            result = account
        case "rename":
            result = accounts.rename_account(engine, account.id, args.name)
        case "lock":
            result = accounts.lock_account(engine, account.id)
        case "unlock":
            result = accounts.unlock_account(engine, account.id)
        case "delete":
            with engine.connect() as connection:
                server_id = connection.execute(select(server_identity.c.id)).scalar_one()
            accounts.delete_account(engine, account.id, args.confirm)
            # After the commit; if this is interrupted, the server's file cleanup finishes it.
            remove_account_files(ServerPaths(configuration.root), account.id)
            print(f"Deleted account {account.id}.", file=stdout)
            directory = backups.backup_directory(ServerPaths(configuration.root), configuration.backup_directory)
            removed, failed = backups.remove_account_backups(directory, server_id, account.id)
            print(f"Removed {len(removed)} account backup(s) of it from {directory}; full backups are kept.", file=stdout)
            if failed:
                raise Refused(
                    "The account was deleted, but these account backups could not be removed: "
                    + ", ".join(str(path) for path in failed)
                )
            return
    print(_describe(result), file=stdout)


def _print_sync_status(status: sync_service.SyncStatus, stdout: TextIO) -> None:
    print(
        f"generation: {status.generation}\nhead: {status.head}\nretained after: {status.retained_after}\n"
        f"open cases: {status.open_cases}",
        file=stdout,
    )
    print("device\tname\tconfirmed position\tlast sequence\tlower bound\tlast confirmation", file=stdout)
    for device in status.devices:
        name = f"{device.name} (revoked)" if device.revoked else device.name
        print(
            f"{device.device_id}\t{name}\t{device.confirmed_position}\t{device.last_sequence}\t{device.lower_bound}\t"
            f"{device.confirmed_at or '-'}",
            file=stdout,
        )
    for replacement in status.replacements:
        print(
            f"replacement {replacement.replacement_id} by {replacement.device_name} ({replacement.device_id}): "
            f"{replacement.state} since {replacement.updated_at}",
            file=stdout,
        )


def report(error: Exception, stderr: TextIO = sys.stderr) -> int:
    """Print why a command was not carried out; return its exit code (usage errors exit 2 in argparse)."""
    if isinstance(error, AccountError):
        print(f"Refused ({error.code}): {error}", file=stderr)
    else:
        print(f"Refused: {error}", file=stderr)
    return REFUSED


def _print_backups(found: list[backups.ListedBackup], stdout: TextIO) -> None:
    print("file\tkind\torigin\taccounts\tcreated\tbytes\tstate", file=stdout)
    for item in found:
        manifest = item.manifest
        if manifest is None:
            print(f"{item.path.name}\t-\t-\t-\t-\t{item.byte_size}\tdamaged", file=stdout)
            continue
        print(
            f"{item.path.name}\t{manifest['kind']}\t{manifest['origin']}\t{','.join(manifest['accounts']) or '-'}\t"
            f"{manifest['created_at']}\t{item.byte_size}\tcomplete",
            file=stdout,
        )


def _restore(args: argparse.Namespace, configuration: ServerConfiguration, stdout: TextIO) -> None:
    """Run ``restore full`` or ``restore account`` and report the new generations."""
    account = args.account if args.kind == "account" else None
    restored = restores.restore(configuration, args.kind, Path(os.path.abspath(args.file)), args.confirm, stdout, account)
    for account_id, generation in sorted(restored.accounts.items()):
        print(f"Restored account {account_id}: generation {generation}.", file=stdout)
    print("Every device of a restored account reads a new snapshot before it syncs again.", file=stdout)
    if restored.suspended:
        print(
            f"{restored.suspended} device(s) were restored suspended (no usable current database of this server); "
            "resume each with 'device resume ACCOUNT DEVICE' or pair it again.",
            file=stdout,
        )


def _schedule(args: argparse.Namespace, configuration: ServerConfiguration, engine: Engine, stdout: TextIO) -> None:
    """Run ``backup schedule show|set|enable|disable`` and print the resulting schedule.

    Raises:
        Refused: Invalid settings; nothing was stored.
    """
    changes: dict[str, object] = {}
    if args.schedule_action in ("enable", "disable"):
        changes["enabled"] = args.schedule_action == "enable"
    elif args.schedule_action == "set":
        if args.interval is not None:
            changes["frequency"] = args.interval
        for option, name in (("hours", "hours"), ("time", "time_of_day")):
            if getattr(args, option) is not None:
                changes[name] = getattr(args, option)
        if args.weekday is not None:
            changes["weekday"] = schedule.WEEKDAYS.index(args.weekday)
        if args.directory is not None:
            changes["directory"] = os.path.abspath(args.directory)
        if args.default_directory:
            changes["directory"] = None
        for name in ("max_count", "max_age_days"):
            if getattr(args, name) is not None:
                changes[name] = getattr(args, name) or None
    if changes:
        try:
            schedule.update_settings(engine, **changes)
        except ValueError as error:
            raise Refused(str(error)) from None
    _print_schedule(schedule.load(engine), ServerPaths(configuration.root), configuration, stdout)


def _print_schedule(
    current: schedule.Schedule, paths: ServerPaths, configuration: ServerConfiguration, stdout: TextIO,
) -> None:
    if current.frequency == "hours":
        interval = f"every {current.hours} hours"
    elif current.frequency == "weekly":
        weekday = schedule.WEEKDAYS[current.weekday] if current.weekday is not None else "?"
        interval = f"weekly on {weekday} at {current.time_of_day} (local time)"
    else:
        interval = f"daily at {current.time_of_day} (local time)"
    directory = schedule.directory_of(current, paths, configuration)
    due = schedule.next_due(current, datetime.now(UTC))
    lines = [
        f"enabled: {'yes' if current.enabled else 'no'}",
        f"interval: {interval}",
        f"directory: {directory}{'' if current.directory else ' (backup directory)'}",
        f"max count: {current.max_count or '-'}",
        f"max age days: {current.max_age_days or '-'}",
        f"next run: {schedule._text(due) if due else '-'}",
        f"last run: {current.last_run_at or '-'}{f' ({current.last_result})' if current.last_result else ''}",
        f"last error: {current.last_error or '-'}",
        f"last success: {current.last_success_at or '-'}{f' ({current.last_backup})' if current.last_backup else ''}",
    ]
    print("\n".join(lines), file=stdout)
