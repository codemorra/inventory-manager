"""Operator commands of the Sync server (``bootstrap``, ``account …``, ``device …``, ``pairing-code create``,
``sync status``).

Commands work directly on the database through the account and device services. They take no root lock, so
they also work while the server runs, but they refuse a Local root, a missing database and a schema
that is not at this version's head; they never create or migrate anything. No output contains a
secret.

Exit codes: 0 done, 1 refused or failed, 2 usage error.
"""

import argparse
import sys
from typing import TextIO

from sqlalchemy import Engine

from . import accounts, devices, sync_service
from .accounts import Account, AccountError
from .configuration import ServerConfiguration
from .database import create_database_engine, schema_status
from .files import remove_account_files
from .root import ServerPaths, check_root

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


def run(args: argparse.Namespace, configuration: ServerConfiguration, stdout: TextIO) -> None:
    """Run the parsed operator command and print its result to ``stdout``.

    Raises:
        Refused, AccountError: The command was not carried out.
        OSError, ValueError, sqlite3.Error, SQLAlchemyError: The root or database cannot be used.
    """
    engine = _open(configuration)
    try:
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
                print("id\tname\tcreated\tlast seen\trevoked", file=stdout)
                for item in devices.list_devices(engine, account.id):
                    print(f"{item.id}\t{item.name}\t{item.created_at}\t{item.last_seen_at or '-'}\t{item.revoked_at or '-'}", file=stdout)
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
                accounts.delete_account(engine, account.id, args.confirm)
                # After the commit; if this is interrupted, the server's file cleanup finishes it.
                remove_account_files(ServerPaths(configuration.root), account.id)
                print(f"Deleted account {account.id}.", file=stdout)
                return
        print(_describe(result), file=stdout)
    finally:
        engine.dispose()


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


def report(error: Exception, stderr: TextIO = sys.stderr) -> int:
    """Print why a command was not carried out; return its exit code (usage errors exit 2 in argparse)."""
    if isinstance(error, AccountError):
        print(f"Refused ({error.code}): {error}", file=stderr)
    else:
        print(f"Refused: {error}", file=stderr)
    return REFUSED
