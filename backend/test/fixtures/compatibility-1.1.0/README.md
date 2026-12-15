# Inventory Manager 1.1.0 compatibility fixture

Generated through the HTTP API on `dev@2a4f3a04bd5da8d2ed248b14ec6795f6a1b95656`
with Node 24. It contains only synthetic data. Use copies for all backend,
import and restore tests. Verify the originals with `sha256sum -c SHA256SUMS`
from this directory.

- `inventory.db` is the closed SQLite database with ten Drizzle migrations.
- `backup.zip` is a native v1 backup with the same logical database and its
  active attachment. `inventory.zip` is a portable v1 export of the inventory.
- `attachment.txt` contains the exact UTF-8 bytes saved as `Prüfung.txt` on
  row `Gerät A`.
- The inventory `Synthetic equipment` has the active field positions
  `Label=0, Condition=2, Files=3, Count=3`. The select field has
  `Ready=0, Repair=2, Spare=2`. Deleting `Removed field` and `Retired`
  before adding `Count` and `Spare` produced the gaps and ties.
- The manual row order is `Gerät A`, then `Gerät B`. The first row selects
  `Ready` and stores a count of zero. The second selects `Repair` and omits
  the count and attachment.

To regenerate in a separate checkout of the exact source revision, install the
locked dependencies, run the root `node scripts/generate-app-version.mjs backend`
command and copy `generate.mjs` to the same relative path in that checkout. Run
from its root with a new output directory:

```sh
node --import ./backend/node_modules/tsx/dist/loader.mjs \
  backend/test/fixtures/compatibility-1.1.0/generate.mjs /tmp/inventory-fixture
```

The regenerated data has the same logical contents. Generated identifiers,
timestamps, ZIP metadata and order within legacy ties can vary, so only the
committed originals have the digests recorded in this directory.

## HTTP comparison

Run the same cases against the base URL of a disposable backend with an empty
data root. The command uploads copies of the reference archives, replaces the
empty inventory data and writes additional test records. It accepts loopback
URLs only. Discard the test data root afterward.

```sh
node backend/test/fixtures/compatibility-1.1.0/compare.ts http://127.0.0.1:8000/api current
```

Use `legacy` with the original 1.1.0 backend. Both modes check restore,
generation, error shapes, independent imports, saved row order, attachment bytes,
and download headers and lifecycle. The modes differ only in K1
ordering expectations:

| Case                         | 1.1.0 (`legacy`)      | Corrected (`current`)         |
| ---------------------------- | --------------------- | ----------------------------- |
| Existing tied positions      | Tie order unspecified | Ascending ID at each position |
| Append field after deletion  | Position 4            | Position 5                    |
| Append option after deletion | Position 3            | Position 4                    |

The Python backend tests validate a copy of the standalone database against
the original migration and schema contract. The frontend's Local integration
tests run these HTTP checks in `current` mode against a fresh Python backend.
The TypeScript backend of 1.1.0 is no longer in the tree (`git show
2a4f3a0:backend/src/<path>`); `generate.mjs` needs a checkout of that revision.
