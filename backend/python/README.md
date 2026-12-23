# Python Local backend

The Local profile is the backend of the desktop application, the local browser
use and the local container. A data root written by 1.1.0 is upgraded in place
after a verified backup (see below). The TypeScript backend of 1.1.0 is no longer
part of the tree. This document names it as the reference for the contracts;
its source is `git show 2a4f3a0:backend/src/<path>`.

From `backend/python` with uv 0.13.10 or later:

```sh
uv run --locked --extra local python -m inventory_local --data-root /path/to/data-copy
uv run --locked --extra local python -m unittest discover -s tests -v
uv audit --locked --python-platform x86_64-unknown-linux-gnu
uv audit --locked --python-platform x86_64-pc-windows-msvc
```

The backend binds to `127.0.0.1` and reports the bound port as a JSON readiness
event on standard output, together with whether SQLite was initialized,
upgraded, or already current
(`{"event": "ready", "port": 47913, "database": "existing"}`). `GET /api/health`
answers `{"status":"ok"}` like the TypeScript backend.

**Database schema.** The original Drizzle SQL and journal (`backend/drizzle`,
installed as `inventory_local/drizzle`) stay byte-exact, as does their ledger
`__drizzle_migrations`. On top of their head, Local has its own Alembic chain in
`inventory_local/migrations` (revision `0001` = Drizzle head, `0002` sync client
tables, `0003` order keys and change capture, `0004` base without server revision, `0005` a started
replacement of the server's data, `0006` prior base documents) with its own `alembic_version`; its revisions are fixed SQL text, so the
stored schema never depends on the installed Alembic or SQLAlchemy version.
At every start the database must equal an in-memory build of a state this
version knows: empty, a Drizzle prefix, the Drizzle head or a known Local
revision (`sqlite_schema` type/name/table/SQL, ledger and revision). Anything
else, a newer or unknown revision or a server database stops startup without a
change. A database below head is migrated by `migration.py` on a working copy
`<database>.upgrade` beside it: the copy is checked (state, `integrity_check`,
`foreign_key_check`), migrated, and checked again (head schema, integrity, and a
content fingerprint: SHA-256 over every row of every table that existed before
the Local revisions, over its previous columns, with each value's storage type,
which must not change).
Active bound attachments without hash get the hash of their stored original
when it has the recorded size; otherwise they are listed in
`sync_integrity_reports`. Then the unchanged database is copied to
`upgrade-backups/schema-<from>-<UTC>-<id>/` (`inventory.db` and a hashed
`manifest.json` with origin and head state and the content fingerprint; free
space for size plus 10 %, at least 64 MiB; never deleted automatically), and
only then is the live file replaced by the copy (checkpoint, no `-wal`/`-shm`/
`-journal` left, rename, directory flush). A crash leaves the old database (the
next start repeats the flow) or the complete new one. The log names the old and
new state and both fingerprints. An empty database is created in place.

**Way back.** Until the first sync write, the database in
`upgrade-backups/schema-drizzle-0009-…/inventory.db` is exactly the database
1.1.0 and the Python Local before the sync client accept: stop the application
and copy it over the live database (together with `upgrade-backups/python-…`
for a root last written by 1.1.0, see below).

A data root last written by 1.1.0 (no `config/.python-local-runtime`) is backed up
before anything changes: `upgrade_backup.py` copies `config/` (without the lock and
Electron's `desktop/`), the data directory tree and the database (SQLite backup API,
compared with its source) to `upgrade-backups/python-<UTC>-<id>/` with a hashed
`manifest.json`, then writes the marker. Not enough free space (size plus 10 %, at
least 64 MiB), an entry that is neither file nor directory, or a mismatching copy
stops startup with exit code 1 and leaves the root unchanged. The user documentation
is in `docs/storage.md`.

Same-origin browser writes require the exact loopback origin and the
`X-Inventory-Local: 1` header. API clients can start the backend with
`--api-token-file` pointing to a private file containing a random URL-safe
token (at least 32 characters) and send it as a bearer token without an Origin.

In a container the service may listen on `0.0.0.0` (`INVENTORY_HOST`) while the
host port is published on loopback only. `INVENTORY_PUBLIC_PORT` names that
published port: `Host` and `Origin` may then be `localhost` or `127.0.0.1` with
that port or with the listening port, and nothing else. Without it only
`127.0.0.1` and the listening port are valid.

The TypeScript environment variables apply with the same rules; a
command-line option wins over its variable:

| Option                     | Variable                           | Meaning                                                                                                |
| -------------------------- | ---------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `--data-root`              | `INVENTORY_DATA_DIR`               | Application root; one of both is required (no repository default)                                      |
| —                          | `INVENTORY_DB_PATH`                | Fixed SQLite file; the data directory then cannot be moved                                             |
| `--frontend-dir`           | `INVENTORY_FRONTEND_DIR`           | Built frontend to serve                                                                                |
| `--port`                   | `INVENTORY_PORT`                   | Listening port; without both a free port is selected                                                   |
| —                          | `INVENTORY_HOST`                   | `127.0.0.1`, or `0.0.0.0` inside a container                                                           |
| —                          | `INVENTORY_PUBLIC_PORT`            | Host port a container publishes; Host and Origin may use it too                                        |
| —                          | `INVENTORY_LOG_LEVEL`              | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`                                                      |
| `--temp-dir`               | —                                  | Temporary working directory, as the desktop passes it (default `temp`)                                 |
| `--device-credential-file` | `INVENTORY_DEVICE_CREDENTIAL_FILE` | Absolute owner-only file (mode 0600) keeping the server device credential; POSIX only                  |
| `--server-ca-file`         | `INVENTORY_SERVER_CA_FILE`         | Absolute PEM file of additional CAs trusted for the server, besides the system store; checked at start |

## Code layout

| Package                                              | Responsibility                                                                                                                                                                                    |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `inventory_domain`                                   | Typed records, input rules, numbering, ordering and revision rules, persistence ports (`ports.py`). No SQL, files or process state.                                                               |
| `inventory_domain.sync`                              | Sync contract rules (`contracts/sync/spec.md`): canonical bytes, content hashes, object documents, three-way merge, open cases and protocol decisions. Checked against `contracts/sync/vectors/`. |
| `inventory_server`                                   | Sync server: configuration, root checks and lock, structured logs, liveness and readiness, accounts, devices, files, sync service and operator commands.                                          |
| `inventory_local.sqlite`                             | Port implementation on the Local schema (unchanged Drizzle tables plus Local revisions).                                                                                                          |
| `inventory_local.routes`, `inventory_local.contract` | FastAPI routes and the Express HTTP conventions.                                                                                                                                                  |
| `inventory_local.sync`                               | Sync client: local projection, remote apply, sync state, transport, originals and the sync run (see "Local sync client").                                                                         |
| `inventory_local` (other modules)                    | Root lock, configuration, migrations, managed originals, v1 exchange, backups, restore, automatic backups, settings, storage relocation, update checks, logs and process control.                 |

The API follows the TypeScript backend: JSON written like `JSON.stringify`
(for example `1.0` becomes `1`), `express.json` body rules with a 1 MiB limit,
`HEAD` on every `GET` route, one ignored trailing slash, `{"detail": "Not Found"}`
for unknown routes and methods, and Zod-compatible `loc`/`type`/`msg` validation
lists. Name comparisons fold case with CPython's Unicode 16.0 database; letters
added in later Unicode versions can compare differently from the TypeScript
backend.

## Sync server

`inventory_server` holds the Sync server (`python -m inventory_server.sync`); it has no web
interface and is operated by its command line. Installation, updates and backups for operators are
described in [`docs/sync-server.md`](../../docs/sync-server.md); this section is the reference. Dependencies are the optional extra `server`
(`uv run --locked --extra server python -m inventory_server.sync --data-root /srv/inventory`).
A server root is separate from a Local root: startup refuses a root with Local markers before it
changes anything, and a second server on the same root is refused by its exclusive lock
(`config/.server-lock.sqlite`).

| Option                              | Variable                                            | Meaning                                                                                   |
| ----------------------------------- | --------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `--data-root`                       | `INVENTORY_DATA_DIR`                                | Absolute application root (`config/`, `logs/`, `data/`); required                         |
| —                                   | `INVENTORY_DATABASE_URL`                            | PostgreSQL URL (`postgresql://user:password@host/db`); without it SQLite `data/server.db` |
| `--host`                            | `INVENTORY_HOST`                                    | Listening address, default `127.0.0.1`; TLS may end at the operator's proxy               |
| `--port`                            | `INVENTORY_PORT`                                    | Listening port, default 8000 (`0` selects a free port)                                    |
| `--log-level`                       | `INVENTORY_LOG_LEVEL`                               | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`                                         |
| `--tls-cert-file`, `--tls-key-file` | `INVENTORY_TLS_CERT_FILE`, `INVENTORY_TLS_KEY_FILE` | PEM certificate chain and owner-only key; the server then speaks HTTPS                    |
| —                                   | `INVENTORY_TRUSTED_PROXIES`                         | Comma-separated proxy addresses or networks whose `X-Forwarded-For`/`-Proto` are used     |
| `--free-space-reserve`              | `INVENTORY_FREE_SPACE_RESERVE`                      | Bytes uploads leave free on the originals' file system, default 1 GiB (1073741824)        |
| `--max-transfers`                   | `INVENTORY_MAX_TRANSFERS`                           | Uploads and downloads running at once, default 16 (1–1024)                                |
| `--feed-retention-days`             | `INVENTORY_FEED_RETENTION_DAYS`                     | Days sync feed entries are kept at most, default 90 (1–36500)                             |
| `--backup-directory`                | `INVENTORY_BACKUP_DIRECTORY`                        | Absolute directory of server backups, default `<root>/backups` (see "Server backups")     |

The server serves HTTPS itself, or plain HTTP on a loopback address, or plain HTTP behind the
trusted proxies; any other plain listener refuses to start. Behind proxies every `/api/` request
must arrive forwarded as `https` (`403 https_required` otherwise), so device credentials never
cross a network unencrypted. API responses are `Cache-Control: no-store`, request bodies are
limited to 64 KiB (sync messages to 16 MiB, streamed upload bodies not at all, see "Server files")
and errors are `{"detail": {"code", "message"}}` (sync answers have their own shape, see "Sync service").

The database URL has no command-line option, because arguments are visible in process listings;
it never appears in logs, errors or readiness answers. Logs are one JSON object per line in
`logs/inventory-server.log` (1 MB, five rotated files). Besides `GET /health/live` and `GET /health/ready`
only the device API (below) exists; everything else answers 404 and no Local system route exists. Readiness answers 200 only if the database answers, the schema is current, the
original storage `data/originals` accepts writes and `config/recovery-pending` is absent; otherwise
503 with a status per check. The readiness event on standard output is
`{"event": "ready", "port": N, "profile": "sync", "database": "initialized"}`; `database` is `initialized`,
`existing` or `upgraded`, and after an upgrade `backup` names the archive written before it. A stop by signal
ends the process with that signal, as Uvicorn re-raises it.

The schema family (`inventory_server/schema.py`, Alembic chain in `inventory_server/migrations/`)
is the same on SQLite (exactly one account, enforced by a unique expression index) and
PostgreSQL (any number of isolated accounts). Startup creates it in an empty database, upgrades a
known older revision and refuses everything else without changing it: a Local database, a
database with other content, an unknown or newer revision or schema family. Every row below an
account carries its `account_id`, and every relation is a composite key including it, so no
reference crosses accounts, whatever writes the row. Revision 0009 dropped the inventory domain
tables of revision 0002, which no server version wrote; it refuses a database in which any of them
holds a row. Revision 0010 adds the replacement tables (`replacements`, `replacement_pages`,
`replacement_documents`); it is additive, and archives of revision 0009 restore. SQLite switches to WAL only after a database was accepted. Several server processes may share a PostgreSQL database; their first
start is serialized by an advisory lock.

**Upgrade.** Before a start migrates an older database it writes a full server backup with all originals
(origin `pre-migration`, see "Server backups") to the backup directory; no option skips it. Without a complete
archive (too little free space, a missing or damaged original, another backup or a restore running) the start
fails and nothing is changed. Because the backup can take long, standard output gets
`{"event": "migration-backup", "from": "0009", "to": "0010"}` before it begins; the server listens only after
the migration. The migration is one transaction: if it fails, the database keeps its old revision and the
archive just written is removed again, so a server that is restarted automatically does not fill the disk. A
process killed during the migration can leave one unneeded archive. After a successful migration the archive
stays until the operator deletes it. Servers of other roots on the same PostgreSQL database must be stopped
before an upgrade; this is not enforced.

Writes go through `inventory_server.store.account_transaction(engine, account_id, generation)`.
It locks the account's data row (a row lock on PostgreSQL, the write lock on SQLite) and rejects a
wrong generation (`generation-changed`). `publish` stores each new object document as canonical
text with its content hash and next revision in `objects` and appends a feed entry with the
documents before and after it at the next position; all entries of one transaction form one
commit. Everything commits or rolls back together, so feed positions are contiguous per account
and generation and follow commit order. Writers that also check the device or hold originals lock
the account data first, then the device (`devices.require_device`), then file rows. The block's
own `connection` is available for further rows of the same transaction.

## Server tests on PostgreSQL

The PostgreSQL tests run when `INVENTORY_TEST_POSTGRES_URL` names a database they may create
schemas in, for example with a throwaway container:

```sh
docker run -d --rm --name inventory-test-postgres -e POSTGRES_PASSWORD=testpass \
  -e POSTGRES_DB=inventory_test -p 127.0.0.1:55432:5432 postgres:17
INVENTORY_TEST_POSTGRES_URL=postgresql://postgres:testpass@127.0.0.1:55432/inventory_test \
  uv run --locked --extra local --extra server python -m unittest discover -s tests -q
```

## Server accounts

Accounts are managed only by the operator on the server's command line; there are no passwords,
roles or web logins, and devices authenticate with their own credentials. Migration 0003 adds
`account_profiles` (name and status `active`/`locked`). Names are NFC, 3–64 characters, without
surrounding spaces or control/format characters, and unique by their case-folded key.

- The first account is created by bootstrap, only while no account exists. On SQLite it stays the
  only account: creating another or deleting it is refused. PostgreSQL holds several isolated
  accounts.
- Locking blocks the account's devices and keeps all data; unlocking restores them. Deleting needs
  the name repeated exactly and removes every row carrying the account's ID in one transaction.

Operator commands follow the server options; without a command the server starts:

```sh
python -m inventory_server.sync --data-root /srv/inventory bootstrap home
python -m inventory_server.sync --data-root /srv/inventory account list
```

| Command                                               | Effect                                                                      |
| ----------------------------------------------------- | --------------------------------------------------------------------------- |
| `bootstrap NAME`                                      | First account; only while no account exists                                 |
| `account list`, `account show ACCOUNT`                | Accounts with ID, name and status                                           |
| `account create NAME`                                 | Further account (PostgreSQL only)                                           |
| `account rename ACCOUNT NAME`                         | Change the name                                                             |
| `account lock ACCOUNT`, `account unlock ACCOUNT`      | Block or allow sync of its devices; data stays                              |
| `account delete ACCOUNT --confirm NAME`               | Delete the account, all its data, originals and account backups             |
| `pairing-code create ACCOUNT`                         | Single-use pairing code, valid for ten minutes                              |
| `device list ACCOUNT`, `device revoke ACCOUNT DEVICE` | Devices with ID, name, times, revocation and suspension; revoke one at once |
| `device resume ACCOUNT DEVICE`                        | Let a device suspended by a restore authenticate again                      |
| `sync status ACCOUNT`                                 | Feed bounds and each device's sync state                                    |

`ACCOUNT` is an ID or a name. Commands read the same options and variables as the server, take no
root lock (they also work while the server runs), and refuse a Local root, a missing database and
a schema that is not current; they create and migrate nothing, so the server must have started
once. They share the maintenance lock `config/.maintenance-lock.sqlite` and are refused at once
while a restore holds it. Exit codes: 0 done, 1 refused (with the reason code on standard error),
2 usage error.

## Devices

A pairing code (80 bits, `XXXX-XXXX-XXXX-XXXX`, ten minutes, single use, also under concurrent
redemption) pairs one device with the account: `POST /api/v1/devices/pair` with `{"code", "name"}`.
The device gets a UUID and a 256-bit secret once and then sends
`Authorization: Bearer <device-id>.<secret>`; the database keeps only SHA-256 values of codes and
secrets. `GET /api/v1/device` shows the device and its account; `POST /api/v1/device/rotate`
returns a new secret that stays pending until the device first uses it, so a lost response leaves
the old one working. Revoked devices, suspended devices (migration 0007, set by a full restore,
see "Server backups") and devices of locked accounts do not authenticate; unlocking restores the
devices, `device resume` a suspended one. Writes made for a device call `devices.require_device` inside the account
write transaction: a revocation or lock committed after the request was authenticated refuses the
write, and one committed later waits for it. Failed pairings (10) and device authentications (20)
are limited per client address in 10 minutes (`429`). Logs name accounts, devices and client
addresses, never codes, secrets or authorization headers.

## Sync service

Devices synchronize with JSON messages of sync contract 1 (`contracts/sync/spec.md` section 11)
under `/api/v1/sync/`, authenticated with the device bearer; the account always comes from the
credential. The confirmed state of an account is its `objects` table: one canonical document per
object (tombstones for deleted ones, cases as objects of kind `case`), stored byte-exactly with
members the server does not know (migration 0006).

| Request                                                                                                           | Answer                                                                                                                     |
| ----------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/v1/sync/hello` `{"contract", "contracts", …}`                                                          | Handshake; `ok` registers the device for the current generation and carries its `device` state                             |
| `GET /api/v1/sync/snapshot?contract=1`                                                                            | Page 1 of a snapshot at the current head: `snapshot`, `page`, `last`, `objects`                                            |
| `GET /api/v1/sync/snapshot?contract=1&snapshot=…&page=N`                                                          | Page N of that snapshot; the last page carries `cursor` and `position`                                                     |
| `GET /api/v1/sync/feed?contract=1&cursor=…`                                                                       | Objects changed after the cursor as of the page end: `objects`, `cursor`, `position`, `head`                               |
| `POST /api/v1/sync/confirm` `{"contract", "cursor", "sequence"}`                                                  | `ok` with the device's confirmed `position` and receipt `lower_bound`                                                      |
| `POST /api/v1/sync/operations` `{"contract", "device_id", "generation", "sequence", "payload_sha256", "payload"}` | `ok` with `position`, `changed` objects and their revisions, opened or updated `cases`; a replay returns the stored answer |
| `POST /api/v1/sync/replacements` `{"contract", "replacement_id", "account_data", "head"}`                         | Start a replacement of the account's data (below): state `staging`                                                         |
| `POST /api/v1/sync/replacements/stage` `{"contract", "replacement_id", "page", "documents"}`                      | Stage one page of live documents: state `staging` with `pages` and `objects`                                               |
| `POST /api/v1/sync/replacements/activate` `{"contract", "replacement_id", "pages", "objects", "digest"}`          | Accept the staged state: state `backing-up`; a repeat answers the current state                                            |
| `GET /api/v1/sync/replacements?contract=1&replacement_id=…`                                                       | State of the device's replacement: `staging`, `backing-up`, `activated` or `failed` with `reason`                          |

Limits announced in the handshake: 500 objects per batch, 1000 objects per page, 16 MiB per
message. The `device` member of an `ok` handshake is the device's state in the current generation
after registration: `last_sequence`, receipt `lower_bound` and confirmed `position` (all `0` when
new); a device that binds anew continues at `last_sequence + 1`. Message bodies are parsed strictly (duplicate members, `NaN`, nesting beyond 64 levels
are `invalid-message`); requests without a body name the contract in the query. Every answer
carries `contract`; refusals are `{"status": "error", "error": code, …}` with `400` (fix or
update the device), `410` (binding, cursor or snapshot no longer valid), `409` (state conflict)
or `503 busy` with `Retry-After`; a missing or revoked credential stays `401`. Cursor and
snapshot errors carry `head` and `retained_after`. Feed pages end after whole commits and hold at
most 1000 objects unless one commit changed more. A snapshot is the state at a fixed head,
rebuilt per page from the current documents and the feed entries after that head, each page in
its own short read transaction; it expires (`snapshot-expired`) once entries after its head are
compacted. Feed and snapshot of another account's data are answered like unknown data.

An operation is decided and applied in one account transaction (account data, then device, then
file rows): the device is re-checked, the operation classified against its stored sequence and
receipts, applied, its answer stored as receipt and its sequence advanced. A replay of an applied
sequence returns the stored answer without effect, whatever the data looks like now. A batch
(`base_position`, optional `base` overrides, `changes`) is merged on the server against the state
at `base_position` overlaid by the overrides (`contracts/sync/spec.md` section 11.5); every merged
document that differs is published, every merge case is opened with a new UUID, and open cases
that list a changed object, and withheld deletions that would now also delete something of it, get
their next version, so an outdated decision is answered `stale-case`. New live attachments hold their original
(`attachment` reference) and opened cases every original they list (`case` reference); if one is
missing the batch is refused with `missing-file` and the hashes to upload. References of deleted
attachments stay until compaction. Refused operations (`invalid-message`, `server-update-required`,
`cursor-expired`, `missing-file`, `busy`) write nothing and consume no sequence. The merge loads
the account's complete state per batch.

A resolution (`type: resolution`, `case_id`, `case_version`, `choice`, and `numbers`, `new_ids`,
`order_key` where used) is decided against the current state: `applied` publishes the changed
documents and the resolved case in one commit, holds the originals of attachments it makes live
(a copied row's attachments reuse the stored original) and drops the case's file references;
`confirmed`, `superseded`, `stale-case`, `invalid-choice`, `invalid-resolution`, `number-changed`
and `number-exhausted` are answered as the contract says. All of them are stored as receipts.

A device confirms the cursor it durably applied and the highest sequence whose answer it stored;
both bounds only move forward and receipts up to the sequence are dropped. Compaction runs at
startup and every ten minutes, one short transaction per account: `retained_after` advances to the
lowest confirmed position of the devices that are not revoked and confirmed within
`--feed-retention-days` (default 90), and past every entry older than that; entries up to it are
deleted. A deleted attachment releases its original when its deletion entry goes. Objects and
tombstones, cases with their originals and unconfirmed receipts stay; receipts of revoked devices
are deleted. A device whose cursor expired reads a snapshot and sends its real base as overrides.

**Replacement of account data** (`contracts/sync/spec.md` section 11.7). A device that compared
its data with the server's and decided to keep its own replaces the account's data: it starts a
replacement with an ID of its choice against the account data and feed head it compared with
(another head is `precondition-failed`), stages its live documents in pages of at most 500 (each
object once; a page sent again with the same documents is accepted) and activates with the number of
pages and documents and their digest. Activation refuses with `invalid-message` an inconsistent
staging, a staged ID the account holds as another kind or as a case, and a reference (parent, group,
cell field, attachment of a cell) to an object that is not staged; with `precondition-failed` (and
the replacement `failed`) a moved head or generation; with `missing-file` and the hashes to upload
an attachment whose original the account lacks; with `busy` (`Retry-After: 10`) while another
replacement of the account or a backup or restore of the root runs. Only the starting device sees
its replacement; any other ID is `unknown-replacement` (`410`).

An accepted replacement (`backing-up`) is a job of the server process. Under the maintenance lock
in `backup` mode it writes an account backup with origin `pre-replacement` to the backup
directory (see "Server backups"; the free-space reserve applies); if that fails, the replacement
fails (`backup-failed`) and nothing changes. Then one transaction checks generation and head again
and activates: staged documents become the objects' documents (revision + 1 where the document
changes, 1 for new objects), every other object becomes a tombstone, the account's cases, their
`case` references and the feed go, `attachment` references follow the staged attachments, the
account data keeps its ID and gets the next generation with `feed_head = retained_after = 0`, and
the starting device is registered in it with sequence 0. The replacement is then `activated` with
the new account data, cursor and position 0; every other device gets `generation-changed`.
Receipts and device states of the earlier generation stay. While the job runs, operations and
confirmations of the account answer `busy` with `Retry-After: 10`; handshakes, feed and snapshot
reads continue. A server start marks every replacement still `backing-up` as `failed`
(`interrupted`); nothing of it was committed. With several server processes on one PostgreSQL
database, a start of one process also fails a replacement another process is running, which the
device then starts again after a new comparison. A staging replacement is dropped 24 hours after
its start, a finished one 30 days after it ended; a new start of the same device drops its earlier
staging or failed replacement. Replacements are never part of a backup, and a restore leaves none.

`sync status ACCOUNT` shows the generation, the feed head, `retained_after`, the open cases and, per device of
the current generation, the confirmed position, last sequence, receipt lower bound and last
confirmation, and a line per replacement that is staging or backing up. Logs name account, device
and error code, never credentials or content.

## Server files

Originals of an account live below `data/originals/<account-id>/`: `staging/<upload-id>` (owner-only,
written by one upload) and `files/<instance-id>` (published, read-only). The database holds the
instances (`file_instances`, states `pending`, `published`, `releasing`), the open uploads
(`file_uploads`) and the references that keep an instance (`file_references`). Instance IDs are
random, never the hash, and an account has at most one published instance per SHA-256; there is no
deduplication across accounts and no answer depends on another account's files.

| Request                                                                                        | Answer                                                                                                                                                        |
| ---------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/v1/uploads` `{"sha256", "byte_size"}`                                               | `200 {"status": "present", "file"}` if the account holds the content, else `201 {"status": "created", "upload": {"id", "offset", "byte_size", "expires_at"}}` |
| `PATCH /api/v1/uploads/{id}`, `Upload-Offset`, `Content-Type: application/offset+octet-stream` | `204` with the new `Upload-Offset`; `409 offset_mismatch` (with the confirmed `Upload-Offset`), `413 upload_too_large`, `507 insufficient_storage`            |
| `HEAD /api/v1/uploads/{id}`                                                                    | `Upload-Offset` and `Upload-Length`                                                                                                                           |
| `POST /api/v1/uploads/{id}/complete`                                                           | `200 {"file": {"sha256", "byte_size"}}`; `409 upload_incomplete`, `422 hash_mismatch` (the upload is deleted)                                                 |
| `DELETE /api/v1/uploads/{id}`                                                                  | `204`                                                                                                                                                         |
| `GET`/`HEAD /api/v1/files/{sha256}`                                                            | the bytes, `ETag` = quoted SHA-256; one `Range: bytes=…` gives `206` with `Content-Range`, a range outside the file `416`                                     |

An upload belongs to the device that created it (others get `404 upload_not_found`) and expires 24
hours after its last confirmed write. A `PATCH` body is streamed to disk with a fixed buffer; bytes
received before a dropped connection are fsynced and confirmed, leftovers past the confirmed
offset are cut before the next write, and no database transaction is open while bytes move.
Completion re-reads the staged file and checks length and SHA-256, then publishes in a crash-safe
order: record the instance as `pending`, move the file into `files/`, and in one transaction re-check
the device, mark the instance `published`, hold it for the device and drop the upload. If another
upload published the same content first, its instance is held instead. Startup finishes or discards
`pending` instances. A held instance (reference kind `upload`, also granted by a `present` answer)
stays for 24 hours so the device can bind it. A revoked device or locked account gets `401` on the
next request and its publication is refused.

There is no file size limit. An upload needs free space for its size plus the reserve, and writing
stops with `507` when free space falls below the reserve or the disk is full, keeping the confirmed
offset. At most `--max-transfers` uploads and downloads run at once, four per device, and a device
has at most 64 open uploads; beyond that the answer is `503 busy` with `Retry-After` or `429
too_many_uploads`.

An instance stays while a reference holds it: `attachment` (a bound attachment row), `upload` (a
device's 24-hour hold), `case` (an open sync case) and `backup` (a running server backup, see "Server backups"). `inventory_server.files.add_reference` and `remove_references` write them inside the holder's
own transaction; adding one needs a published instance of the hash, so it fails while the instance
is being released. Cleanup runs at startup and every ten minutes, each stage in its own short
transaction followed by the file operation, so the next run finishes an interrupted one: expire
uploads (not while a request writes them) and holds; mark an unreferenced instance `releasing`
(after locking it and counting its references); delete its file, then its row. A new upload of a
hash being released publishes a new instance with a new ID, which the release never touches. The
same run removes staging files older than an hour without an upload, published files without an
instance and the trees of deleted accounts. `account delete` removes the account's rows in its
transaction and then its `data/originals/<account-id>/` tree; cleanup finishes an interrupted removal.

## Server backups

Server backups are written by the operator command line while the server may run; they are not
encrypted and never offered over the API. Local backups (below) are a separate format.

| Command                                           | Effect                                                                     |
| ------------------------------------------------- | -------------------------------------------------------------------------- |
| `backup create full [--directory DIR]`            | Every account with server identity, devices and originals                  |
| `backup create account ACCOUNT [--directory DIR]` | One account's data and originals, without devices or server identity       |
| `backup list [--directory DIR]`                   | File, kind, origin, accounts, creation time, size and `complete`/`damaged` |
| `backup verify FILE`                              | Check every member; needs no data root or database                         |

The directory is `--directory`, else `--backup-directory`/`INVENTORY_BACKUP_DIRECTORY`, else
`<root>/backups`; it is created owner-only and archives are written owner-only.

**Format v1.** One ZIP file (ZIP64) `inventory-server-<kind>-<UTC>-<run>.zip`. `manifest.json`, the
last member, names format and version, kind (`full`, `account`), origin (`manual`, `scheduled`,
`pre-restore`, `pre-replacement`, `pre-migration`), dialect, Alembic schema revision and family, server identity, the accounts, the
creation time and every member with path, byte size and SHA-256; a table member also has its columns
and row count. Tables are JSON Lines below `tables/`, parents first, one JSON array of the column
values per row ordered by primary key; values are strings, integers or `null`, so nothing is
converted. Originals are stored as `originals/<account-id>/<sha256>`. Captured are the server
identity and devices (full only) and per account its account and data rows, profile, objects, feed
entries, and the published instances held by `attachment` or `case`
references with those references. Uploads, `upload` holds, pairing codes, the device sync state and
receipts are never captured.

**Older revisions.** A `pre-migration` archive holds the captured tables and columns the database has at its own
revision and names that revision; a restore creates this revision, loads the rows and migrates them. Every later
migration must keep this working: an archive of every earlier revision stays restorable.
`tests/test_server_migration_backup.py` checks it for each known revision.

**Capture.** All rows come from one read snapshot (PostgreSQL `REPEATABLE READ READ ONLY`, SQLite
one read transaction under WAL), so they agree with each other while devices keep syncing. Before
the snapshot the run holds every referenced original with a `backup` reference (holder ID = run ID)
in a short transaction; after it, originals published in between are held too. The bytes are then
copied and their size and SHA-256 checked outside any transaction, so cleanup cannot release an
original the archive needs. If one was released in the short gap after the snapshot the run fails
and is simply repeated. The archive is written as `*.partial`, flushed and renamed only when
complete; a failed run removes it. The run's references are dropped at the end, also on failure;
references and partial files of a crashed run are removed by the next run, and references also at
server start while no backup runs.

**Limits.** One backup at a time per root (maintenance lock in `backup` mode; operator commands
continue). Before writing, the run checks that the target file system has the estimated size (held
originals plus the database's size) and `--free-space-reserve` free; a full disk while writing fails
the run without leaving an archive. Originals are read sequentially with a 1 MiB buffer.

**Account deletion.** `account delete` also deletes the account backups of that account in the
backup directory (`--backup-directory`, else `<root>/backups`) after the database commit; full
backups, damaged files and other directories stay, and the output says how many were removed. A file
that cannot be deleted makes the command exit 1 naming it; the account itself is already deleted.

**Verify.** `backup verify` checks the manifest (format, kind, dialect, a schema revision this
version knows, family), that the ZIP members are exactly those listed, and every member's size,
SHA-256 and, for tables, row shape, value types, account scope and row count. It names the first
failing member; a truncated file is refused as not a complete archive. `backup list` reads only ZIP
directories and manifests.

### Restore

| Command                                             | Effect                                                        |
| --------------------------------------------------- | ------------------------------------------------------------- |
| `restore full FILE --confirm full`                  | Replace the whole server state by a full backup               |
| `restore account ACCOUNT FILE --confirm ACCOUNT_ID` | Replace one existing account's data by its own account backup |

**Preconditions.** The server is stopped: a restore takes the root lock and is refused while the
server of this root runs; operator commands and backups are refused meanwhile (maintenance lock in
`restore` mode). Servers of other roots that share the PostgreSQL database must be stopped by the
operator; the restoring transaction locks every table against them. The archive is verified first
and must be of the requested kind and dialect (no transfer between SQLite and PostgreSQL) with a
schema revision this version knows; an older one is migrated, a newer one refused. Archives of
revisions up to 0008 list the inventory domain tables; they restore only when those are empty. An account
backup restores only into the existing account with the same ID; a deleted account returns only
with a full restore. The current database decides the rest: without one (SQLite file absent or
empty, PostgreSQL schema without tables) nothing is backed up; an unusable one (damaged, foreign,
another revision) is refused until the operator moves it away or the server upgraded it; otherwise
a pre-restore backup of the same kind (origin `pre-restore`) is written to the backup directory, and
its failure stops the restore. Free space for the working copy and the originals plus the reserve is
checked before any change.

**Working copy and activation.** The archive is loaded at its revision into a working copy
(SQLite: `data/server.db.restore` or `data/server.db.account-restore`; PostgreSQL: a temporary schema
in the restoring transaction), migrated to head, adjusted (below) and checked (schema, accounts,
server identity, relations, an archived original for every instance). The originals are then
written to `files/` as published, read-only instances. The output then states the point of no
return. A full restore on SQLite writes `config/recovery-pending`, folds the old database's WAL into
it and removes its side files, renames the working file over `data/server.db` and removes the
marker; a crash after the marker is completed at the next server start, before it serves, or the next restore (a start that cannot complete it fails). Every other restore commits one transaction. A failure or crash
before activation keeps the current state; written originals without rows are removed by the
normal file cleanup, which also releases instances the restored state no longer references.

**Restored state.** Every restored account gets generation `max(archive, current) + 1` with an empty
feed (`feed_head = retained_after = 0`); objects keep their documents and revisions; device sync
states, receipts, uploads and their holds are dropped, so every device gets `generation-changed` and
reads a new snapshot. Attachment references kept only for dropped feed entries (deleted attachments)
are dropped with them. Pairing codes are never restored, and a full restore also drops the current
ones. A full restore keeps the archive's server identity; if the current database is usable and has
that server identity, the devices come from it (revocations and new devices kept, devices only in the
archive dropped, devices of accounts not in the archive dropped with their accounts). Otherwise every
non-revoked device of the archive is restored **suspended**: it gets `401` until `device resume` or a
new pairing. In that case the generations the devices hold are unknown, so every restored account also gets a
new account data ID: a resumed device gets `foreign-account-data`, pauses and rejoins through a comparison, without old operations. An account restore replaces only that
account's account data, objects, inventory domain rows and `attachment`/`case` references; it keeps
the account, its profile, devices and pairing codes, reuses a published instance of the same content,
and leaves every other account untouched.

### Scheduled backups

The running server writes scheduled full backups (origin `scheduled`) in a background thread; account
backups are manual only. The settings are stored in the database (migration 0008, table
`backup_schedule`), so they change while the server runs, and a full restore keeps the current ones
(they are not archive content).

| Command                                                                                                | Effect                                                           |
| ------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------- |
| `backup schedule show`                                                                                 | Settings, next run, last run with result and error, last success |
| `backup schedule enable`, `backup schedule disable`                                                    | Switch scheduled backups on or off; existing files stay          |
| `backup schedule set [--interval daily\|weekly\|hours] [--hours N] [--time HH:MM] [--weekday mon…sun]` | Interval; daily and weekly at a local time of day                |
| `backup schedule set [--directory DIR \| --default-directory] [--max-count N] [--max-age-days N]`      | Target directory and retention (`0`: no limit)                   |

Defaults: disabled, daily at 03:00, the backup directory, no retention limit. Daily and weekly slots
use the OS local time zone like Local's automatic backups and follow daylight saving time; `hours N`
runs N hours after the last success. A slot is due while no scheduled backup succeeded since it
began, so a slot missed while the server was down runs once at the next start; the server checks
every minute. A failed run records its error and is retried 30 minutes later; a run is postponed
while another backup or a restore holds the maintenance lock.

Retention runs only after a successful run and only on scheduled full backups of this server in the
schedule's directory: it keeps at most `--max-count` of them and removes those older than
`--max-age-days`, but never the backup just written. Backups of any other origin,
archives of other servers and damaged files are never pruned, and a failed run prunes nothing.

## Local device credential

The Local backend pairs with a Sync server through `POST /api/device-credential/pair`
(`{"origin": "https://…", "code", "name"}`, the code from the server's `pairing-code create`),
shows the result through `GET /api/device-credential` (origin, account, device, storage kind,
whether it survives a restart and whether a system keychain protects it; never the secret), accepts
a credential typed in by hand with `PUT` and forgets it with `DELETE`. Pairing needs an `https`
origin, verifies the certificate against the system trust store plus `--server-ca-file`, and
follows no redirects. The credential is only ever sent to the origin it was issued for. It is kept
in one of three places:

| Store     | When                                | Where                                                                                                                                                                                                                                                                                  |
| --------- | ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `file`    | `--device-credential-file` is given | The named file, written atomically with mode 0600; refused if it is not a regular file of this user without group or other access, and on Windows                                                                                                                                      |
| `desktop` | Started by the desktop host         | `config/device-credential.bin`, encrypted with Electron `safeStorage`; without a protecting keychain (Linux `basic_text` or `unknown`) `config/device-credential.json` with mode 0600, reported as `protected: false`. Handed over on the private standard input, never in an argument |
| `memory`  | Otherwise                           | Process memory only; lost at exit                                                                                                                                                                                                                                                      |

The keychain is consulted only once a credential is stored or must be read. A credential the
keychain can no longer decrypt is reported without its content; pair the device again.

## Local sync client

The Local backend synchronizes its data with one Sync server account (contract 1,
`contracts/sync/spec.md`); the sync runs only inside the Local backend process. A binding is made
through the comparison routes below; `app.state.sync` (`inventory_local.sync.runner.SyncRunner`)
runs them and `app.state.sync_worker` (`inventory_local.sync.worker.SyncWorker`) decides when (see
"Automatic sync"). Without a binding every Local function behaves as before.

**Sync state** (Local revisions `0002`–`0006`): `sync_binding` (origin, account data ID and
generation, device ID, state `active`/`paused`/`locked` with reason and missing capabilities,
cursor, feed position, last used device sequence), `sync_base` (the last confirmed document of
every object as canonical text with its content hash, and the prior live document a remote deletion
replaced while local changes were pending), `sync_marks` (unconfirmed local changes
with a change counter and edit base), `sync_operations` with `sync_operation_objects` (outgoing
operations, persisted before the first send, with their answer), `sync_cases` (cases received
from the server), `sync_protected_originals` (originals an operation or a case still needs) and
`sync_integrity_reports` (local objects that cannot be published: `missing-hash`,
`duplicate-cell`, `unsupported-requires`, `original-missing`, `batch-limit`) and
`sync_replacement` (a replacement of the server's data this device started: ID, origin, device,
replaced account data, compared head, change-clock horizon, phase). Each changes in one local
transaction together with what it describes.

**Change capture.** Triggers on the domain tables mark every changed synchronized object (group,
inventory, field, option, template, item including its cells, bound attachment) in `sync_marks`
in the same transaction, with the next value of `sync_clock`, whatever wrote the row (routes,
imports, templates, cascades, example data, raw SQL). Only content columns count; views,
settings, revisions, times and positions are never marked. Items, fields and options carry an
`order_key` (contract section 5.8) that follows the integer positions of the 1.1.0 API: before
every write transaction commits, the containers whose rows were inserted or moved get keys in
position order, keeping a longest increasing run, so only created or moved rows get new keys.
Rows that received equal keys from two devices keep them until their container changes locally;
then one of them gets a new key (a move that keeps the order).

**A run** (`SyncEngine.run`): hello with the binding → send the pending operations in sequence
order (an unanswered one with the same sequence and payload, then queued resolutions) → read the
feed to its head (a complete snapshot without cursor or after `cursor-expired`/`invalid-cursor`) →
build a batch from the marks → persist it → send it → read the feed → … → let objects of answered
operations follow the confirmed state → confirm the applied position and the highest answered
sequence; answered operations up to the confirmed lower bound are dropped (except the latest
resolution of an open case answered with an error, see "Conflicts"). After the handshake the local
sequence must equal the server's `device.last_sequence`, or every sequence after the server's must
be a pending operation; otherwise the binding pauses (`sequence-mismatch`). A sequence is never
reused for another payload; a batch the server refused without consuming its sequence
(`cursor-expired`) is rebuilt with the same sequence, and operations queued after it move down by
one.

- **Remote apply** (`sync/apply.py`) writes documents with their UUIDs and stored values, without
  today's input rules, and advances local item, configuration and template revisions, so an open
  editor gets the existing revision conflict. A feed page or snapshot, its base documents and the
  new position commit in one transaction, after the originals it needs are verified locally; a
  document whose `requires` names a capability this version lacks locks the binding
  (`unsupported-requires`) without moving the position. A marked object is not overwritten: its
  base advances and the document the local change was made on stays as edit base, sent as `base`
  override with the next batch so the server merges against it (also after a snapshot). If the
  object turns out unchanged against its edit base (saved without a change, or changed back), the
  mark is cleared and the row follows the confirmed state in the same transaction. A
  tombstone that replaces a live base while local changes are pending keeps that base as prior
  document (what the device proposed, if it never read the object confirmed); a batch sends the prior document of every object its changes reference (structural
  parents, the group, cell fields and IDs in cells, transitively) as `base` override too, so a row
  edited offline in an inventory deleted elsewhere becomes a `deletion` case of the inventory, and
  restoring brings back the inventory with the edited rows and what they reference. Prior documents
  are dropped once no change is pending. Remote apply marks nothing. Absence from a page or
  snapshot never deletes.
- **Batches** (`sync/units.py`) hold at most `max_batch_objects` objects and `max_message_bytes`:
  live changes in kind order (an item with its new attachments, a new field with its options), then
  deletions children first. An object that exceeds one batch with its attachments is reported (`batch-limit`) and held back
  until it fits; the report goes once the object has nothing left to send. The
  server refuses a batch after which a live object refers to a deleted one, so a deletion goes out
  only when no live confirmed object outside it needs what it deletes. If such an object is held back
  here, the deletion waits. If the server kept it against this device's proposal (in a case), the
  deletion is withdrawn: everything it covers returns to the confirmed state, and the user decides
  the case and deletes again. If this device had not seen it when deleting (a new row, value or
  group assignment), its base without the reference is sent along, so the server opens a `deletion`
  case. An object and everything deleted under it go out together; only a deletion larger than one
  batch is split, rows with their attachments first and those changed elsewhere before all others. A
  local object is
  projected from its rows plus the members of its base this version does not know, byte-exact. An
  `ok` answer is stored and clears every mark not changed again since the batch was built (a
  newer change keeps the proposed document as its edit base, also when it is made before the rows
  follow the answer; if the server withheld a new object, a newer change proposes it as new again). A proposal the server withheld into
  a case leaves the confirmed state; the device's rows follow it and the case keeps the
  alternative. If that brings back an attachment, its original is provided first (see "Originals").
- **Answers**: `missing-file` → upload the listed originals (of attachments the batch makes live, and
  of those only its `base` names, which the server released after their deletion) and resend; an
  original of the latter this device does not hold either is gone, so the batch is rebuilt without
  it; `busy`, a transport error
  or a failed transfer → end the run, keep the operation (a `Retry-After` of the sync answer or the
  file refusal is kept in the run result); `sequence-gap` → send the pending operations from
  `expected` first, else pause; the decision answers of a resolution (`stale-case`,
  `invalid-choice`, `invalid-resolution`, `number-changed`, `number-exhausted`) are stored as its
  answer and never pause; `replay-mismatch`, `sequence-compacted`,
  `invalid-message` → pause; `unsupported-contract`, `client-update-required`,
  `server-update-required` → `locked`; `generation-changed`, `foreign-account-data`,
  `unknown-generation`, `unknown-device` and `401` → `paused` (the first four need a comparison). A paused or locked binding runs no
  more requests; local work and capture continue.
- **Originals**: before a batch the original of every attachment it makes live is verified (size,
  SHA-256); a missing one holds back the item with its attachments and is reported. Uploads use
  the server file protocol (create, `PATCH` with `Upload-Offset`, `HEAD` after a lost request,
  complete). An attachment received for the first time is copied from a local original with the
  same verified content or downloaded by its SHA-256 into `<id>.upload` (resumed with one byte
  range), verified and published as `<id>.blob` before the apply commits. The same applies to an
  attachment that returns to the confirmed state, for example after a withheld deletion whose
  original was already removed; without its original nothing is written and the next run tries
  again. Originals of pending
  operations and stored open cases are protected from cleanup (also after unbinding) and included
  in Local backups; cleanup also skips an original a running apply needs again and those of
  attachments deleted elsewhere while a local change is pending (their prior document is kept).
- **Transport**: `HttpsTransport` sends requests only to the bound origin over TLS (system trust
  plus `--server-ca-file`), with the stored device credential, without following redirects and
  with an answer size limit. Tests drive the real server app in-process.

**Comparison and binding.** A binding is made, and a binding paused by `generation-changed`,
`foreign-account-data`, `unknown-generation`, `unknown-device` or `device-mismatch` (also a
binding whose device differs from the paired credential, after pairing with another server) is
rejoined, only through a comparison (`inventory_local/sync/control.py`, `comparison.py`; contract
section 11.8). Until then nothing is sent and pending changes, operations, cases and protected
originals stay; operations of the earlier binding are never resent.

| Route                                               | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /api/sync/status`                              | Credential (as `GET /api/device-credential`), suggested device name (the host name), binding (origin, account data, device, state, reason, missing capabilities, position, whether a rejoin is needed), pending changes and operations, open cases of the binding, earlier conflicts (stored cases of another account data or generation), integrity reports, the kept preview, the last confirmation job, `automatic` (see "Automatic sync") and `data_version`                                                                                                                            |
| `POST /api/sync/comparison`                         | Hello without account data and a complete snapshot, compared object by object with the local projection: counts per kind of `equal`, `local_only`, `server_only`, `deleted_here` (live on the server, deleted locally), `deleted_on_server` and `different`; originals to upload (local live attachments the server lacks; take local and merge) and to download (server live attachments without a local copy; take server, merge and connect) with bytes; pending changes and operations, open server cases, earlier conflicts, unpublishable objects and capabilities the snapshot needs |
| `POST /api/sync/comparison/{id}/confirm` `{choice}` | Starts the confirmation as a background job (`202` with the job); its phase and result appear in the status                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `POST /api/sync/disconnect`                         | Removes the binding as a backup restore does (base, cursor, marks, operations and a started replacement retired; stored cases and their originals kept as earlier conflicts) and deletes the device credential; local data stays. Answers the status. The server operator revokes the device; reconnecting needs a new pairing code                                                                                                                                                                                                                                                         |
| `GET /api/sync/cases`                               | Every stored case with its document (both sides' values) and `objects`, the confirmed documents it names with their parents and the fields of named rows (for names, field types, options and file names); `earlier` marks cases of another account data or generation, or all without a binding                                                                                                                                                                                                                                                                                            |
| `GET /api/sync/integrity-reports`                   | The local objects that cannot be published (`kind`, `id`, `problem`, `detail`, `reported_at`), with the object's `name` (an attachment's file name) and its `inventory` name where they exist                                                                                                                                                                                                                                                                                                                                                                                               |
| `DELETE /api/sync/cases/{case_id}`                  | Dismisses an earlier conflict and releases the originals it protects (`204`); a case of the current binding is `409 sync_case_current`                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `GET /api/sync/cases/{case_id}/choices`             | The choices of an open case of the binding (see "Conflicts")                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `POST /api/sync/cases/{case_id}/resolution`         | Queues a decision on an open case of the binding (`202` with the case; see "Conflicts")                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

The preview is kept for 30 minutes and used up by a confirmation; a new comparison replaces it.
With one side empty (no object or case on the server, or no active local object) the only choice is
`connect`; with data on both sides `take-local`, `take-server` and `merge`. Comparisons and jobs
never run beside a sync run or an exclusive storage operation, and one job at a time. Confirming any
choice retires the earlier binding's operations; their originals are released in the same
transaction that creates the new binding.

- **Connect and merge** bind anew at the snapshot's position in one transaction: fresh sync state
  (earlier marks, base and operations retired with their protected originals; stored cases kept),
  every active local object marked, then the snapshot applied. Objects equal on both sides get their
  base and lose their mark; differing ones keep the local version with an absent edit base, so the
  server opens a `creation` case (or a `deletion` case against its tombstone, or when the object is
  deleted here before the first run sent it); server-only objects
  and server-live objects deleted locally are written. Then a run sends the marks. Merge needs no
  re-check and no backup.
- **Take server** re-checks the server (account data and head unchanged since the preview) and the
  local change clock, downloads the originals of the snapshot's live attachments, then runs as an
  exclusive storage operation: a Local `pre-restore` backup (a failure changes nothing), then one
  transaction re-checks the change clock, removes every active local object the snapshot lacks (as
  a remote tombstone does), writes every snapshot document, stores the server's cases and binds at
  the snapshot's position. Afterwards the data generation changes (stale writes get
  `409 application_data_changed`), prepared imports and exports are reset, and a run catches up.
  A changed side fails the job with `sync_preview_outdated`; compare again.
- **Take local** (`replacement.py`, contract section 11.7) re-checks the server's account data and
  the change clock, reads the live local projection with the clock (the horizon), records the
  replacement, starts it at the compared head (a changed head is `sync_preview_outdated`), stages
  pages within `max_batch_objects` and `max_message_bytes`, activates it with the digest and uploads
  originals the server reports missing. The server backs up the account and activates a new
  generation; the job asks for the state until `activated`, then binds in one transaction: the new
  generation's snapshot becomes the base, marks up to the horizon are confirmed, later changes stay
  marked and are proposed against the uploaded documents, and objects the server does not hold live
  (unpublishable ones) stay local and marked. `failed`, an unknown replacement or a lost staging
  after a restart remove the record and leave the earlier binding unchanged
  (`sync_replacement_failed` with the reason). While the record exists no batch is sent; a lost
  answer or a restart is resolved by the next run or comparison, which asks for the state.
- **Errors** (`detail.code`): `sync_not_paired`, `sync_already_bound`, `sync_busy` (a sync run or
  storage operation; `reason` `running` or `storage-busy`), `sync_job_running`,
  `sync_preview_not_found` (expired, used or replaced), `invalid_sync_choice`,
  `sync_unauthorized`, `sync_server_refused` (`reason` is the server's code),
  `server_unreachable`, `server_certificate_untrusted`, `sync_replacement_pending` (the server is
  still replacing its data), `sync_case_not_found`, `sync_case_current`,
  `device_credential_not_removed`, `sync_not_bound`, `sync_not_active`, `sync_rejoin_needed`,
  `sync_case_earlier`, `sync_case_resolved`, `sync_case_changed`, `sync_resolution_pending`,
  `sync_resolution_invalid` (`400`), `sync_choices_outdated`; a job also ends with `sync_preview_outdated`,
  `sync_backup_failed`, `sync_replacement_failed`, `sync_original_unavailable` or `sync_failed`.

**Automatic sync** (`sync/worker.py`). One worker per Local backend process (desktop, browser and
container profiles) starts with the app, never delays startup or local work, and stops at shutdown;
a running run then ends before its next request (`interrupted`, `closing`). Once per second it
looks at the change clock, the binding and a started replacement. A run starts:

- 5 s after the last local change (the change clock advanced, whatever wrote it); later changes
  restart the quiet time;
- 2 s after the start and 5 minutes after the last run (also the run of a confirmed comparison);
- at once on `POST /api/sync/run` or `resume`, regardless of the backoff, and when a credential is
  entered again after a restart of the memory store.

Triggers during a run lead to one follow-up run. An interrupted run (transport error, `busy`, file
`503`/`507`, incomplete snapshot, a replacement the server still backs up) is retried after a
backoff of 10 s, doubling up to 5 minutes; a `Retry-After` is the minimum; a successful run resets
it. Other sync work or an exclusive storage operation delays a run by 2 s without growing the
backoff. A paused binding runs only after `resume`; a locked one is set active and run once at
every start, and `server-update-required` again at every periodic interval. Without a credential
(memory store after a restart) nothing runs until one is entered.

| Route                   | Purpose                                                                                                                                                                                                                                                                                                                                                                         |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/sync/run`    | Sync now: the next run starts at once (`409 sync_not_active` when paused or locked)                                                                                                                                                                                                                                                                                             |
| `POST /api/sync/pause`  | Stops automatic sync, persisted as `paused`/`user` across restarts; a running run finishes                                                                                                                                                                                                                                                                                      |
| `POST /api/sync/resume` | Sets the binding active and runs now: after a user pause, and as "retry" after `unauthorized` (after `device resume` or `account unlock`), `original-missing`, an internal error code or an update lock. A rejoin reason (`generation-changed`, `foreign-account-data`, `unknown-generation`, `unknown-device`, `device-mismatch`) is `409 sync_rejoin_needed`: compare instead |

All three answer the status and need a binding (`409 sync_not_bound`). The status's `automatic`
holds `enabled` (runs may start: an active binding without a rejoin, or a replacement to settle),
`running`, `next_run` (time, or `null`), `last_run` (outcome, code, end time and counts) and
`backoff` (seconds, or `null`); `data_version` grows whenever sync work wrote server data or cases
into the Local data, so open pages refresh what they show (it starts at 0 with the process).

**Conflicts** (`sync/resolutions.py`, contract sections 10 and 11.6). Only an open case of the
current binding is decided (`sync_case_earlier` for an earlier conflict, `sync_case_resolved`,
`sync_rejoin_needed`). `choices` lists every choice the case allows (`confirmed`, `proposed`, and
`both` for a row) decided over the device's confirmed base: `numbers` (`{item ID: {field ID:
number}}`) the decision assigns, and for `both` new `new_ids` for the copy and its attachments and an
`order_key` directly after the original; a choice that cannot be decided on that base has an
`error` (`number-exhausted`, `invalid-resolution`) instead. The decision posts `case_version`,
`choice` and the `numbers` shown, for `both` also the offered `new_ids` and `order_key`
(`sync_case_changed` for another case version, `sync_choices_outdated` when the copy needs other
IDs now, `sync_resolution_pending` while an earlier decision on the case waits or was taken). It is
stored as an operation with the next sequence and a run is requested; offline it waits for the next
run. `GET /api/sync/cases` shows each case's latest decision as `resolution` (`state` `pending` or
`answered`, `case_version`, `choice`, `numbers`, `answer`). Answers never pause the binding:
`applied` and `confirmed` are done when the feed brings the resolved case; `superseded` (another
decision was taken) writes a `proposed` or `both` alternative as a local change, so the next batch
proposes it again (decided on what the device shows now: changes made since the decision win, and a
deletion that would remove one of them is dropped; what a restore brings back is proposed on
its state before the deletion and becomes a `deletion` case again); `stale-case` (decide again on the new
version), `number-changed` (the new `numbers`; decide again), `number-exhausted`,
`invalid-choice` and `invalid-resolution` stay with the open case until the next decision.

`bind_first` (one side empty, used internally) remains; a new binding starts from fresh sync state
and continues after the server's `device.last_sequence`. A backup restore removes the binding (see
"Backups and restore").

At most one run per data root runs at a time; a run does not start during an exclusive storage
operation, and such an operation waits for a running run. Each run logs one line with its outcome
and counts, each refusal its code, `head` and `retained_after`; never content or secrets.

## API coverage

All 71 operations in `inventory_local/docs/openapi.json` are served:

| Area               | Operations                                                                                                                                                                          |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Health             | `GET /health`                                                                                                                                                                       |
| Groups             | `GET`, `POST /inventory-groups`; `PATCH`, `DELETE /inventory-groups/{group_id}`                                                                                                     |
| Inventories        | `GET`, `POST /inventories`; `GET`, `PATCH`, `DELETE /inventories/{inventory_id}`; `GET`, `PATCH …/configuration`                                                                    |
| Fields and options | `GET`, `POST …/fields`; `GET`, `PATCH`, `DELETE …/fields/{field_id}`; `GET`, `POST …/options`; `PATCH`, `DELETE …/options/{option_id}`                                              |
| Rows               | `GET`, `POST`, `PATCH …/items`; `GET`, `PATCH`, `DELETE …/items/{item_id}`                                                                                                          |
| Files              | `POST …/attachments`; `GET`, `DELETE …/attachments/{attachment_id}`; `GET …/download`, `GET …/preview`                                                                              |
| Exchange           | `POST …/exports`; `GET …/exports/{export_id}/download`; `DELETE …/exports/{export_id}`; `POST /inventory-imports`; `GET`, `DELETE /inventory-imports/{import_id}`; `POST …/confirm` |
| Table imports      | `POST /inventory-table-imports`; `GET`, `DELETE …/{import_id}`; `GET …/rows`; `POST …/validate`; `POST …/confirm`                                                                   |
| Templates          | `GET`, `POST /inventory-templates`; `GET`, `PATCH`, `DELETE /inventory-templates/{template_id}`; `POST …/inventories`                                                               |
| Preferences        | `GET`, `PATCH /application-settings`; `GET /inventory-view-preferences`; `GET`, `PUT …/view-preferences`                                                                            |
| Backups            | `GET`, `POST /backups`; `GET`, `HEAD /backups/{filename}/download`; `DELETE /backups/{filename}`; `POST /backup-restores`; `GET`, `DELETE /backup-restores/{id}`; `POST …/confirm`  |
| Automatic backups  | `GET`, `PUT /backups/schedule`                                                                                                                                                      |
| Storage locations  | `GET`, `PUT`, `DELETE /storage-locations`                                                                                                                                           |
| Updates            | `GET /application-update`                                                                                                                                                           |

## API modes and documentation

With a frontend directory the API is served below `/api`, and `/health`,
`/docs`, `/redoc` and `/openapi.json` also answer at the root. The frontend
serves its built files (without index files, redirects or hidden files) and
returns `index.html` with `Cache-Control: no-cache` for `/`, `/settings` and
the inventory item and field pages, but only to clients that accept HTML.
Without a frontend directory the API answers both below `/api` and at the
root, for development clients. `/api/docs` and `/api/redoc` show the
unchanged `inventory_local/docs/openapi.json` with the bundled Swagger UI and ReDoc
files; the document carries the application version.

The TypeScript backend grants CORS to `http://localhost:5173` and
`http://127.0.0.1:5173` for the Vite development server. The Local backend
grants CORS to no origin: the development server proxies `/api` to the backend
(`frontend/vite.config.ts`, backend port from `INVENTORY_PORT`, default 8000) and
presents its own origin as the backend's loopback origin, so the browser never
calls the backend directly. Writes still need `X-Inventory-Local: 1`, which the
frontend always sends.

Remaining deviations from the TypeScript backend:

- Writes need the exact origin and `X-Inventory-Local: 1`, or the API token;
  the TypeScript backend accepts any write.
- No CORS: `OPTIONS` requests answer like unknown routes and no response carries `Access-Control-*` headers.
- `index.html` additionally carries `Content-Security-Policy` and
  `X-Content-Type-Options: nosniff`.
- A valid inventory archive with foreign bytes before or after the ZIP data is
  accepted; the TypeScript backend rejected it. Every entry is still verified.
- The readiness event carries the database state instead of `GET /health`.
- The update check needs the system CA certificates (for example the
  `ca-certificates` package); Node.js ships its own.
- Name comparisons, internationalized URLs and ZIP encodings differ as
  described in their sections.

## Ported configuration API

Groups (list, create, rename, delete), inventories, fields and field options
(list, create, read, update, delete), the configuration editor (read, atomic
save with revision check) and inventory templates (list, create, read, update,
delete, create an inventory) match the TypeScript contracts.

Deletions keep tombstones as the TypeScript backend does: names, cell values
and file metadata are cleared and the records stay as deleted. Deleting a field
clears its cells, options and files and advances the revision of affected rows;
deleting an inventory also removes its saved view and clears content of fields
and rows deleted earlier. Cells keep references to deleted options.

## Managed files

Uploads stream into a private `<id>.upload` file, which becomes `<id>.blob`
before its metadata is committed; an interrupted or failed upload leaves
neither. Previews are served only for PNG, GIF, WebP and JPEG originals
recognized by their signature (at most 25 MiB and 40 megapixels); other files
answer `415 attachment_preview_unavailable` and remain downloadable.

Originals of deleted files are removed after the deletion commits: after every
API write, at startup and every minute. A removal that fails keeps the file
marked for removal and is retried; uploads that were never saved expire after
24 hours, and unreferenced generated files older than 24 hours are swept.
Other files in the attachment directory are left alone.

## Inventory exchange

Inventories are exported as v1 archives (`inventory.json` and the originals)
or as CSV and Markdown tables without attachment columns. An export is written
completely to a private workspace under `temp` before its single-use download;
it expires after 15 minutes and fails with `409` when the inventory changes
meanwhile. ZIP entries are encoded differently from the TypeScript backend, so
archive sizes differ; both backends read each other's archives.

An uploaded archive is copied and fully verified (layout, manifest rules, CRC
and SHA-256 of every original) before its preview is returned. Confirming it
copies the originals into managed storage and then publishes the inventory in
one transaction; a repeated identical confirmation returns the same
inventory. Previews and receipts expire after 30 minutes, and workspaces left
by an interrupted process are removed after 24 hours.

## Table imports

CSV (comma, semicolon or tab) and Markdown pipe tables in UTF-8 are read into
an in-memory preview of at most 64 MiB, 1,000 columns, 100,000 rows and
1,000,000 cells, without assigning field types. A mapping names the columns to
import, their new field types and, for multiple choice, a cell separator;
validation reports every failing source cell, and confirmation publishes the
inventory in one transaction. Previews and receipts expire after 30 minutes.

## Backups and restore

A manual backup holds new requests, waits for running requests, downloads
and cleanup passes, and then writes a ZIP with `backup.json`, a consistent
SQLite snapshot (including committed WAL content) and every active original.
The ZIP is written and fully verified in a private directory beside the
backup directory before it is published under its generated name. Startup
removes abandoned backup workspaces. A running download protects its archive
from deletion. Archives with unreadable metadata stay listed with `null`
metadata.

A restore preview copies the stored or uploaded archive, verifies it,
migrates its database (Drizzle head of 1.1.0 and earlier Python backups, or a
known Local revision; anything newer is `invalid_backup_archive`) on the
private copy as a start does, without upgrade backup, and checks it against the
installed schema and the saved-data rules; it expires after 30 minutes. The
restored data has no sync binding, on the same and on any other installation:
binding, base, cursor, change marks, outgoing operations and a started
replacement of the server's data are retired; stored cases and the originals they protect stay. Besides every active
original a backup holds every original sync protects (`attachments/<id>.blob`,
format `version 1` unchanged), and cleanup keeps those originals. Confirming verifies the copy again, creates a
`pre-restore` backup of the current data, stages the database and originals
beside their targets and writes `config/.restore-journal.json`. The swap
keeps the previous data until the activation is recorded; any failure before
that rolls back. A completed restore changes the data generation
(`X-Inventory-Generation`), so writes sent for the previous data fail with
`409 application_data_changed`, and it invalidates prepared exports and
imports. The receipt in `config/.restore-receipt.json` answers repeated
confirmations, also after a restart. Startup completes or rolls back an
interrupted restore of either backend before SQLite is opened. If that
recovery fails while the backend runs, it answers every request with `503`
until it is restarted. Settings, logs and backups are not part of a restore.

## Automatic backups

The policy (`disabled`, `daily` or `weekly`, keeping 1 to 1,000 automatic
backups) is stored in `config/settings.json` and saved only at the expected
settings revision. A damaged or unsupported settings document is never
replaced; the schedule then answers `503`. A day or week is a calendar
period in the operating system's time zone, and a week starts on Monday.
A period is satisfied only by a successful automatic backup recorded in
`config/.automatic-backups.json`; manual and pre-restore backups never count.

The check runs at startup before requests are served, every minute and after
a saved schedule. A due backup is created like a manual one, with the
identity recorded first, so an interrupted publication is verified and
adopted after a restart instead of creating another backup. A failed
attempt is retried after five minutes. Retention then deletes only the
oldest automatic backups that the ledger still matches; archives that are
being downloaded, replaced or unreadable are kept and retried. A damaged
ledger is preserved and the schedule answers `503`.

## Settings and storage locations

`config/settings.json` holds the appearance preferences, the backup policy
and the storage locations. Every change is checked against the document
revision and written atomically in the TypeScript format; a damaged or
unsupported document is never replaced, its routes answer `503`, and the
backend does not start with it.

Data and backups can move to other directories. Destinations must be empty,
separate from each other and from the configuration, log and temporary
directories, also through links. `PUT /storage-locations` records the move
in the settings and carries it out at once while requests and background
work are held: each directory is copied into a marked staging directory,
compared by digest with its source and renamed into place, and the source
is kept under a private name until the settings switch to the new
locations. Any failure before that switch restores the previous directories
and reports `moveFailed`; afterwards the old copies are removed, also at a
later start if that fails. A move recorded or interrupted by either backend
is completed or rolled back at the next start before SQLite is opened.
With `INVENTORY_DB_PATH` only the backups can move. `DELETE
/storage-locations` discards a recorded move that has not been activated.
The command-line restore and example operations need a fresh root with the
default locations.

## Updates, logs and shutdown

`GET /application-update` compares the application version from the root
`package.json` (packages keep the version they were built with) with the
latest published release of the public GitHub repository. Like the
TypeScript backend it sends no credentials, follows no redirects, uses no
proxy, ends the whole check after seven seconds, shares one check between
concurrent requests and pauses checks after a rate limit until GitHub's retry
time. Certificates are verified with the system trust store; on Linux the
distribution CA bundle is loaded explicitly, and `SSL_CERT_FILE` and
`SSL_CERT_DIR` still apply. `Retry-After` dates are read as HTTP dates.

The server writes `logs/inventory-manager.log` in the TypeScript line format,
from `INVENTORY_LOG_LEVEL` on, and rotates it at 1,000,000 bytes into up to
five numbered files. The log records startup, shutdown, manual backups and
restores, and failures with their traceback; it never contains the API
token. Uvicorn's own messages stay on standard error. Command-line operations
do not write the log.

On a signal or when the desktop parent closes its control stream, the
backend refuses requests that have not started yet with `503`, stops
automatic backups, finishes a running backup, restore or storage move, and
then stops accepting connections. Running requests and downloads are
completed without a time limit, as in the TypeScript backend. Finally the
managed files are cleaned up, background work is awaited and the database is
closed.

## Rows and cell values

Rows can be listed, created, read, replaced and deleted (with the expected row
revision), and the table editor saves changed, new and reordered rows in one
transaction. Values of all 13 field types follow the TypeScript rules; stored
values stay readable and unchanged until a client replaces them. A new ID field
numbers existing rows by creation time.

Saved table views (sort, hidden columns, wrapping, column widths) have their own
revision, starting at 0, and are normalized against the active fields on every
read and write. View responses, including errors, are sent with
`Cache-Control: no-store`.

URL values are checked like `new URL()` in Node.js. ASCII hosts match exactly.
For non-ASCII hosts the standard library lacks the UTS #46 mapping table, so
mapping, validity and joiner rules are approximated from CPython's Unicode 16.0
database; rare internationalized hosts can be judged differently from the
TypeScript backend. Hosts with right-to-left labels follow the Bidi rule of the
URL standard (RFC 5893). Node.js builds differ there, so the Python tests check them.

The command-line exchange checks operate with the application stopped. Use a fresh
destination root for restore and a new filename for export. The restore applies
the same archive and database checks as the HTTP restore. The commands report
the verified manifest as JSON.

```sh
uv run --locked --extra local python -m inventory_local --data-root /path/to/copy \
  --restore-backup ../test/fixtures/compatibility-1.1.0/backup.zip
uv run --locked --extra local python -m inventory_local --data-root /path/to/copy \
  --export-archive INVENTORY_ID /path/to/export.zip
uv run --locked --extra local python -m inventory_local --inspect-archive /path/to/export.zip
```

The frontend's Local integration tests start this backend and run the
frontend services against it. They also run the published 1.1.0 contract
checks (`backend/test/fixtures/compatibility-1.1.0/compare.ts`) against a fresh
install, including the HTTP restore and the exchange round trip. Install the
locked npm dependencies in `frontend`. From the repository root on Linux:

```sh
INVENTORY_LOCAL_PYTHON="$PWD/backend/python/.venv/bin/python" \
  npm --prefix frontend run test -- test/local-backend.integration.test.ts
```

## Browser check

To use the editor in a browser against this backend, build the frontend and serve
it from the backend. From the repository root on Linux:

```sh
VITE_API_BASE_URL=/api \
  npm --prefix frontend run build -- --outDir "$PWD/dist/python-ui" --emptyOutDir
DATA_ROOT="$(mktemp -d)"
cd backend/python
uv run --locked --extra local python -m inventory_local --data-root "$DATA_ROOT" \
  --port 47913 --frontend-dir "$PWD/../../dist/python-ui"
```

Open `http://127.0.0.1:47913/` in the browser. If startup reports `Address
already in use`, choose another `--port`. Writes are accepted only from that
exact origin, so use `127.0.0.1` rather than `localhost`. The data root stays
in place after the backend stops; reuse it with the same `--data-root` to
check persistence. For development use `npm run dev:backend` and
`npm run dev:frontend` from the repository root instead.

## Desktop package and container

From the repository root on AMD64 Linux or Windows, build with Node.js 24 and
uv 0.13.10 or later. Set `INVENTORY_UV` to select a specific uv binary. The
build obtains managed CPython 3.14.10 and installs the locked `local` extra and
`package` group in its staging directory.

```sh
npm run build:desktop:dir
node desktop/scripts/smoke-frozen.mjs
```

The package is `dist/onedir/inventory-manager`; copy the entire directory. The app
starts without installed development runtimes. The frozen CLI is
`resources/app-runtime/python/inventory-local` (`inventory-local.exe` on
Windows). Its `--data-root ABSOLUTE_PATH --prepare-example BACKUP` test helper
creates a fresh sample with automatic IDs from a reference backup such as
`backend/test/fixtures/compatibility-1.1.0/backup.zip`; the smoke test uses it.

The desktop parent and frozen backend communicate over inherited private
streams. The frontend and API use the same bound loopback origin. CI builds
AMD64 packages on Ubuntu 24.04 and Windows Server 2025 and verifies the Linux
glibc ABI. The frozen backend uses glibc and `libz.so.1`, provided by
`libc6` and `zlib1g` in the tested Debian Stable and Ubuntu LTS base images.
SQLite is bundled with CPython.

The container image (`Dockerfile`, Debian 13 with the locked dependencies and
`ca-certificates`) is exercised by `node scripts/smoke-docker.mjs`: fresh
install, restart, loopback origin rules and the upgrade of a 1.1.0 volume.
