# Python Local qualification

The Local profile is a separate compatibility build. Pass a disposable copy
of a data root with the default layout (`data/inventory.db` and
`data/attachments/`) or use an empty root. The root lock is shared with the
TypeScript backend. The regular application entry points continue to use
TypeScript.

From `backend/python` with uv 0.13.10 or later:

```sh
uv run --locked --extra local python -m inventory_local --data-root /path/to/data-copy
uv run --locked --extra local python -m unittest discover -s tests -v
uv audit --locked --python-platform x86_64-unknown-linux-gnu
uv audit --locked --python-platform x86_64-pc-windows-msvc
```

The backend binds to `127.0.0.1` and reports the bound port as a JSON readiness
event on standard output. `GET /api/health` reports whether SQLite was
initialized, upgraded from a verified Drizzle prefix, or already current.
The installed migration directory contains the original Drizzle SQL and
journal. Unexpected schemas and histories stop startup.

Same-origin browser writes require the exact loopback origin and the
`X-Inventory-Local: 1` header. API clients can start the backend with
`--api-token-file` pointing to a private file containing a random URL-safe
token (at least 32 characters) and send it as a bearer token without an Origin.

## Code layout

| Package                                              | Responsibility                                                                                                                      |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `inventory_domain`                                   | Typed records, input rules, numbering, ordering and revision rules, persistence ports (`ports.py`). No SQL, files or process state. |
| `inventory_local.sqlite`                             | Port implementation on the unchanged Drizzle schema.                                                                                |
| `inventory_local.routes`, `inventory_local.contract` | FastAPI routes and the Express HTTP conventions.                                                                                    |
| `inventory_local` (other modules)                    | Root lock, migrations, managed originals, v1 exchange and process control.                                                          |

The API follows the TypeScript backend: JSON written like `JSON.stringify`
(for example `1.0` becomes `1`), `express.json` body rules with a 1 MiB limit,
`HEAD` on every `GET` route, one ignored trailing slash, `{"detail": "Not Found"}`
for unknown routes and methods, and Zod-compatible `loc`/`type`/`msg` validation
lists. Name comparisons fold case with CPython's Unicode 16.0 database; letters
added in later Unicode versions can compare differently from the TypeScript
backend.

## Ported configuration API

Groups (list, create, rename, delete), inventories (list, create, read, update),
fields (list, create, read, update), field options (list, create, rename), the
configuration editor (read, atomic save with revision check) and inventory
templates (list, create, read, update, delete, create an inventory) match the
TypeScript contracts. Until the deletion cascade is ported, deleting fields or
options in the configuration editor fails with
`invalid_inventory_field_configuration` and leaves the configuration unchanged.

## Rows and cell values

Rows can be listed, created, read and replaced (with the expected row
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
TypeScript backend.

The v1 exchange checks operate with the application stopped. Use a fresh
destination root for restore and a new filename for export. The commands
report the verified manifest as JSON.

```sh
uv run --locked --extra local python -m inventory_local --data-root /path/to/copy \
  --restore-backup ../test/fixtures/compatibility-1.1.0/backup.zip
uv run --locked --extra local python -m inventory_local --data-root /path/to/copy \
  --export-archive INVENTORY_ID /path/to/export.zip
uv run --locked --extra local python -m inventory_local --inspect-archive /path/to/export.zip
```

For the HTTP comparison, install the locked npm dependencies in `backend`
and `frontend`. From the repository root on Linux:

```sh
INVENTORY_QUALIFICATION_PYTHON="$PWD/backend/python/.venv/bin/python" \
  npm --prefix frontend run test -- test/local-python.integration.test.ts
```

## Desktop test package

From the repository root on AMD64 Linux or Windows, build with Node.js 24 and
uv 0.13.10 or later. Set `INVENTORY_QUALIFICATION_UV` to select a specific uv
binary. The build obtains managed CPython 3.14.10 and installs the locked
`local` extra and `package` group in its staging directory.

```sh
npm run build:desktop:python-qualification
node desktop/scripts/smoke-python-qualification.mjs
```

Copy the entire output directory in
`dist/python-qualification/inventory-manager-python-qualification`. The app
starts without installed development runtimes. The frozen CLI is
`resources/app-runtime/python/inventory-local` (`inventory-local.exe` on
Windows). Its `--data-root ABSOLUTE_PATH --prepare-example` command creates a
fresh sample with automatic IDs from the bundled synthetic backup. Open the
Electron application with `--data-root ABSOLUTE_PATH` to edit the sample.
The bundled `backup.zip`, `inventory.zip` and `attachment.txt` are under
`resources/app-runtime/python/_internal/inventory_local/example`.

The desktop parent and frozen backend communicate over inherited private
streams. The frontend and API use the same bound loopback origin. CI builds
AMD64 packages on Ubuntu 24.04 and Windows Server 2025 and verifies the Linux
glibc ABI. The frozen backend uses glibc and `libz.so.1`, provided by
`libc6` and `zlib1g` in the tested Debian Stable and Ubuntu LTS base images.
SQLite is bundled with CPython. Manual acceptance covers Arch Linux and
Windows 11. Debian and Ubuntu desktop testing follows in the later platform
qualification.
