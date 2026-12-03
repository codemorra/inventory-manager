import assert from "node:assert/strict";
import { copyFile, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { inspectRestoreDatabase } from "../src/backups/restore-database.js";
import { loadConfig } from "../src/config.js";
import { startServer } from "../src/server.js";
import { compareCompatibility } from "./fixtures/compatibility-1.1.0/compare.js";

test("preserves the published HTTP contracts of the 1.1.0 fixture", async () => {
  const root = await mkdtemp(join(tmpdir(), "inventory-http-compatibility-"));
  let runtime: Awaited<ReturnType<typeof startServer>> | undefined;
  try {
    const databaseCopy = join(root, "reference.db");
    await copyFile(
      new URL("./fixtures/compatibility-1.1.0/inventory.db", import.meta.url),
      databaseCopy,
    );
    assert.deepEqual(inspectRestoreDatabase(databaseCopy), {
      inventories: 1,
      items: 2,
      attachments: 1,
    });
    runtime = await startServer({
      ...loadConfig({ INVENTORY_DATA_DIR: root }),
      port: 0,
    });
    const address = runtime.server.address();
    assert.ok(address && typeof address === "object");
    await compareCompatibility(`http://127.0.0.1:${address.port}/api`);
  } finally {
    await runtime?.stop();
    await rm(root, { recursive: true, force: true });
  }
});
