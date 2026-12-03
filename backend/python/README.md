# Python Local qualification

The Local profile is a separate compatibility build. Pass a disposable copy
of a data root with the default layout (`data/inventory.db` and
`data/attachments/`) or use an empty root. The root lock is shared with the
TypeScript backend. The regular application entry points continue to use
TypeScript.

From `backend/python` with uv 0.11.18 or later:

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

The existing frontend services qualify a single table save with text, number,
select, attachment and automatic ID fields. One transaction covers row
replacements, file claims, number allocation and manual order. Other saved
field types can be read. The qualification backend rejects edits to inventories
with field types outside this set.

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
